"""Real-inbox mode: Leash reads a real mailbox over IMAP and saves its replies there as drafts.

Started by `leash up --real` (docs/real-inbox.md). Standard library only: imaplib, smtplib, ssl, email.

Reading (ImapPoller)
    Every poll_seconds it opens the watched folder (INBOX) READ-ONLY (IMAP EXAMINE) and fetches new
    messages with BODY.PEEK[], so nothing is marked read. Each one goes into the local MailStore through
    deliver_inbound(), the same function the sandbox SMTP server uses, so everything after that point
    (supervisor, firewall, reader, planner, policy, executor) is unchanged. There is no code here that
    stores flags, copies, moves, deletes or expunges anything in the real mailbox.
    On the very first start it only notes the newest UID: mail that was already there is never read.
    The UIDVALIDITY and the last UID handled are saved in runtime/imap-state.json after every message,
    and each message's local name comes from its UID, so a restart neither skips nor repeats one.
    While the kill switch is engaged the poller does not touch the mailbox at all.

Writing (Outbox, used by tools/mail.py in real mode)
    drafts (the default): each reply, whole (text and invite.ics), is APPENDed to the Drafts folder,
        found by its \\Drafts special-use flag (RFC 6154; "[Gmail]/Drafts" on Gmail), else "Drafts".
        Nothing is sent: the owner reads the draft and sends it, or deletes it.
    send (only when LEASH_REAL_SEND=1): SMTP with login over implicit TLS (port 465) or STARTTLS
        (any other port). It never logs in without TLS.
    Both run inside the executor, after the same policy check, undo window and kill switch as a sandbox
    send, and the result is read back (the draft is searched for by its Message-ID).

Secrets come only from the environment (.env). They are never printed or logged: any error text that
could reach the console, the trace or the dashboard goes through redact() first.
"""
from __future__ import annotations

import hashlib
import imaplib
import json
import os
import re
import smtplib
import ssl
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from email import policy as email_policy
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from email.utils import parseaddr
from typing import Callable, Iterable

from .audit import AuditLog
from .config import Config
from .killswitch import KillSwitch
from .mailstore import MailStore
from .sandbox.mailserver import LOCAL_NAME, deliver_inbound

SEND_ENV = "LEASH_REAL_SEND"
PASSWORD_ENVS = ("LEASH_IMAP_PASSWORD", "LEASH_REAL_SMTP_PASSWORD", "LEASH_CALDAV_PASSWORD")


class RealMailError(Exception):
    """A step against the real mailbox failed. Its text has been through redact()."""


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _app_password(pw: str) -> str:
    """Google shows an app password as four groups of four letters. The spaces are not part of it."""
    return pw.replace(" ", "") if re.fullmatch(r"[A-Za-z]{4}( [A-Za-z]{4}){3}", pw) else pw


def _port(raw: str, default: int) -> int:
    try:
        return int(raw) if raw else default
    except ValueError:
        return -1  # problems() names the setting


def mask(address: str) -> str:
    """me@example.com -> me****@example.com: enough to recognise, for console lines and screen recordings."""
    local, _, domain = address.partition("@")
    return f"{local[:2]}****@{domain}" if domain else "****"


def redact(text: object, secrets: Iterable[str]) -> str:
    out = str(text)
    for s in sorted({x for x in secrets if x and len(x) >= 4}, key=len, reverse=True):
        out = out.replace(s, "[redacted]")
    return out


@dataclass(frozen=True)
class RealSettings:
    imap_host: str
    imap_port: int
    user: str
    password: str = field(repr=False)
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str = field(repr=False)
    send: bool
    mailbox: str
    poll_seconds: float
    max_per_poll: int
    drafts_folder: str
    timeout: float = 30.0
    # Optional: a calendar on a real CalDAV server (https + basic auth). Empty = the local sandbox calendar.
    caldav_url: str = ""
    caldav_user: str = ""
    caldav_password: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, cfg: Config) -> "RealSettings":
        password = _app_password(_env("LEASH_IMAP_PASSWORD"))
        return cls(imap_host=_env("LEASH_IMAP_HOST"), imap_port=_port(_env("LEASH_IMAP_PORT"), 993),
                   user=_env("LEASH_IMAP_USER"), password=password,
                   smtp_host=_env("LEASH_REAL_SMTP_HOST"), smtp_port=_port(_env("LEASH_REAL_SMTP_PORT"), 465),
                   smtp_user=_env("LEASH_REAL_SMTP_USER") or _env("LEASH_IMAP_USER"),
                   smtp_password=_app_password(_env("LEASH_REAL_SMTP_PASSWORD")) or password,
                   send=_env(SEND_ENV) == "1",
                   mailbox=str(cfg.inb("real.mailbox", "INBOX") or "INBOX"),
                   poll_seconds=max(5.0, float(cfg.inb("real.poll_seconds", 30) or 30)),
                   max_per_poll=max(1, int(cfg.inb("real.max_per_poll", 25) or 25)),
                   drafts_folder=str(cfg.inb("real.drafts_folder", "") or ""),
                   caldav_url=_env("LEASH_CALDAV_URL"),
                   caldav_user=_env("LEASH_CALDAV_USER") or _env("LEASH_IMAP_USER"),
                   caldav_password=_app_password(_env("LEASH_CALDAV_PASSWORD")) or password)

    @property
    def mode(self) -> str:
        return "send" if self.send else "drafts"

    @property
    def caldav_where(self) -> str:
        """The calendar server's address without the path (the path often holds the account name)."""
        parts = urllib.parse.urlsplit(self.caldav_url)
        return f"{parts.scheme}://{parts.hostname}" if parts.hostname else "(no host)"

    def secrets(self) -> list[str]:
        return [s for s in {self.password, self.smtp_password, self.caldav_password,
                            *(os.environ.get(n, "") for n in PASSWORD_ENVS)} if s]

    def problems(self) -> list[str]:
        """What is missing or wrong, by setting name. Never a value."""
        out = [f"{name} is not set in .env" for name, value in
               (("LEASH_IMAP_HOST", self.imap_host), ("LEASH_IMAP_USER", self.user),
                ("LEASH_IMAP_PASSWORD", self.password)) if not value]
        if not 0 < self.imap_port < 65536:
            out.append("LEASH_IMAP_PORT is not a port number")
        if self.user and "@" not in self.user:
            out.append("LEASH_IMAP_USER should be the full email address")
        if self.send and not self.smtp_host:
            out.append(f"{SEND_ENV}=1 but LEASH_REAL_SMTP_HOST is not set")
        if self.smtp_host and not 0 < self.smtp_port < 65536:
            out.append("LEASH_REAL_SMTP_PORT is not a port number")
        if self.caldav_url:
            parts = urllib.parse.urlsplit(self.caldav_url)
            local = parts.hostname in ("127.0.0.1", "localhost", "::1")  # the same rule as CalendarTool.from_url
            if parts.scheme != "https" and not (parts.scheme == "http" and local):
                out.append("LEASH_CALDAV_URL must start with https:// (basic auth sends the password each time)")
            if not self.caldav_user or not self.caldav_password:
                out.append("LEASH_CALDAV_URL is set but there is no CalDAV login (LEASH_CALDAV_USER, LEASH_CALDAV_PASSWORD)")
        return out

    def calendar(self, cfg: Config):
        """The real CalDAV calendar when LEASH_CALDAV_URL is set, else None (the local sandbox calendar)."""
        if not self.caldav_url:
            return None
        from .tools.calendar import CalendarTool
        return CalendarTool.from_url(self.caldav_url, self.caldav_user, self.caldav_password, cfg.timezone)


def describe(s: RealSettings) -> list[str]:
    """What `leash up --real` prints at start. No secrets, and the address only masked."""
    lines = [f"[imap] reading {s.mailbox} of {mask(s.user)} on {s.imap_host}:{s.imap_port} "
             f"(TLS, read-only, BODY.PEEK; never marks, moves or deletes anything)"]
    if s.send:
        lines.append(f"[mail] SEND MODE ({SEND_ENV}=1): replies go out through {s.smtp_host}:{s.smtp_port} "
                     f"after the policy check and the undo window")
    else:
        lines.append("[mail] drafts mode: replies are saved in your Drafts folder; nothing is sent")
    if s.caldav_url:
        lines.append(f"[caldav] your calendar on {s.caldav_where} (CalDAV over https): Leash reads busy time and "
                     f"adds only its own tentative holds and follow-ups; it never deletes anything")
    else:
        lines.append("[caldav] the local sandbox calendar (set LEASH_CALDAV_URL to use a real CalDAV calendar)")
    return lines


# ---- IMAP helpers --------------------------------------------------------------
def _q(text: str) -> str:
    """An IMAP quoted string: mailbox names such as "[Gmail]/Drafts", and Message-IDs."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ints(data) -> list[int]:
    out: list[int] = []
    for chunk in data or []:
        if isinstance(chunk, tuple):
            chunk = chunk[0]
        if isinstance(chunk, (bytes, bytearray)):
            out += [int(x) for x in bytes(chunk).split() if x.isdigit()]
    return out


def _first_int(data) -> int | None:
    found = _ints(data)
    return found[0] if found else None


def _logout(conn) -> None:
    try:
        conn.logout()
    except Exception:
        pass


def imap_connect(s: RealSettings):
    """Log in over TLS (IMAP4_SSL, certificate checked). Plain IMAP is never used."""
    conn = imaplib.IMAP4_SSL(s.imap_host, s.imap_port, ssl_context=ssl.create_default_context(), timeout=s.timeout)
    try:
        typ, _ = conn.login(s.user, s.password)
        if typ != "OK":
            raise RealMailError("the IMAP server refused the login")
    except BaseException:
        _logout(conn)
        raise
    return conn


def examine(conn, mailbox: str) -> tuple[int, int | None, int]:
    """Open `mailbox` read-only (EXAMINE). Returns (UIDVALIDITY, UIDNEXT or None, number of messages)."""
    typ, data = conn.select(_q(mailbox), readonly=True)
    if typ != "OK":
        raise RealMailError(f"could not open {mailbox} read-only")
    uidvalidity = _first_int(conn.response("UIDVALIDITY")[1])
    if uidvalidity is None:
        raise RealMailError(f"the server sent no UIDVALIDITY for {mailbox}")
    return uidvalidity, _first_int(conn.response("UIDNEXT")[1]), _first_int(data) or 0


def fetch_peek(conn, uid: int) -> bytes | None:
    """The whole message, fetched with BODY.PEEK[] so the server does not mark it read."""
    typ, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
    if typ != "OK":
        raise RealMailError(f"could not fetch UID {uid}")
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            m = re.search(rb"\bUID (\d+)", bytes(item[0] or b""))
            if m and int(m.group(1)) != uid:
                continue
            return bytes(item[1])
    return None  # gone: its owner moved or deleted it in the meantime


_LIST = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.*)$', re.I)


def _unquote(raw: bytes) -> str:
    s = raw.strip().decode("ascii", "replace")
    if len(s) >= 2 and s[0] == s[-1] == '"':
        s = re.sub(r"\\(.)", r"\1", s[1:-1])
    return s


def find_drafts_folder(conn) -> str:
    """The folder with the \\Drafts special-use flag (RFC 6154), else one named Drafts, else "Drafts"."""
    typ, data = conn.list()
    names: list[str] = []
    for item in (data or []) if typ == "OK" else []:
        head, literal = (item[0], item[1]) if isinstance(item, tuple) else (item, None)
        m = _LIST.match(bytes(head)) if isinstance(head, (bytes, bytearray)) else None
        if not m:
            continue
        name = bytes(literal).decode("ascii", "replace") if literal is not None else _unquote(m.group("name"))
        if b"\\drafts" in m.group("flags").lower().split():
            return name
        names.append(name)
    for name in names:
        if re.split(r"[/.]", name)[-1].lower() == "drafts":
            return name
    return "Drafts"


def _draft_is_there(conn, folder: str, message_id: str) -> bool:
    """Read-back: open the Drafts folder read-only and look the draft up by its Message-ID."""
    try:
        typ, _ = conn.select(_q(folder), readonly=True)
        if typ != "OK":
            return False
        typ, data = conn.uid("SEARCH", "HEADER", "Message-ID", _q(message_id))
        return typ == "OK" and bool(_ints(data))
    except Exception:
        return False


def _smtp_open(s: RealSettings, timeout: float):
    """An SMTP connection that is encrypted before the login: implicit TLS on 465, STARTTLS otherwise.
    If the server cannot do STARTTLS, starttls() raises and nothing is sent in the clear."""
    ctx = ssl.create_default_context()
    if s.smtp_port == 465:
        return smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, local_hostname=LOCAL_NAME, timeout=timeout,
                                context=ctx), "implicit TLS"
    conn = smtplib.SMTP(s.smtp_host, s.smtp_port, local_hostname=LOCAL_NAME, timeout=timeout)
    try:
        conn.ehlo()
        conn.starttls(context=ctx)
        conn.ehlo()
    except BaseException:
        conn.close()
        raise
    return conn, "STARTTLS"


def message_bytes(msg: EmailMessage) -> bytes:
    return msg.as_bytes(policy=msg.policy.clone(linesep="\r\n"))


class Outbox:
    """Where a real-mode reply goes once the executor lets it out: the Drafts folder, or (opt-in) SMTP."""

    def __init__(self, s: RealSettings):
        self.s = s
        self.results: dict[str, dict] = {}  # Message-ID -> outcome, for the executor's read-back

    def deliver(self, msg: EmailMessage, timeout: float = 30.0) -> dict:
        mid = str(msg.get("Message-ID", "")).strip()
        try:
            res = self._send(msg, timeout) if self.s.send else self._draft(msg)
        except Exception as e:
            raise RealMailError(redact(f"{type(e).__name__}: {e}", self.s.secrets())[:400]) from None
        self.results[mid] = res
        return res

    def _draft(self, msg: EmailMessage) -> dict:
        mid = str(msg.get("Message-ID", "")).strip()
        conn = imap_connect(self.s)
        try:
            folder = self.s.drafts_folder or find_drafts_folder(conn)
            typ, data = conn.append(_q(folder), "(\\Draft \\Seen)", None, message_bytes(msg))
            if typ != "OK":
                raise RealMailError(f"the server did not save the draft in {folder}")
            text = b" ".join(bytes(x) for x in data or [] if isinstance(x, (bytes, bytearray)))
            m = re.search(rb"APPENDUID \d+ (\d+)", text)
            found = _draft_is_there(conn, folder, mid)
        finally:
            _logout(conn)
        return {"mode": "draft", "folder": folder, "uid": int(m.group(1)) if m else None, "verified": found,
                "refused": {}}

    def _send(self, msg: EmailMessage, timeout: float) -> dict:
        conn, tls = _smtp_open(self.s, timeout)
        with conn:
            conn.login(self.s.smtp_user, self.s.smtp_password)
            refused = {k: str(v) for k, v in (conn.send_message(msg) or {}).items()}
        # "verified" here means the server accepted it for every recipient; delivery itself cannot be seen.
        return {"mode": "sent", "via": f"{self.s.smtp_host}:{self.s.smtp_port} ({tls})", "verified": not refused,
                "refused": refused}


# ---- reading -----------------------------------------------------------------------
class ImapPoller:
    """Copies new mail from the real mailbox into the local inbox. Read-only on the server."""

    def __init__(self, cfg: Config, s: RealSettings, log: Callable[[str], None] = print):
        self.cfg, self.s, self.log = cfg, s, log
        self.store = MailStore(cfg.paths.mail)
        self.ks = KillSwitch(cfg.paths.kill_file)
        self.audit = AuditLog(cfg.paths.runs / "imap.jsonl", "imap")
        self.state_file = cfg.paths.runtime / "imap-state.json"
        # Which account the saved UIDs belong to, without writing the address itself to disk.
        self.account = hashlib.sha256(f"{s.imap_host}|{s.user.lower()}|{s.mailbox}".encode()).hexdigest()[:16]
        self.conn = None
        self._paused = False
        self._stop = threading.Event()
        self.thread: threading.Thread | None = None

    # ---- state ------------------------------------------------------------------
    def state(self) -> dict | None:
        try:
            st = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return st if isinstance(st, dict) and st.get("account") == self.account else None

    def _save(self, uidvalidity: int, last_uid: int) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_name(self.state_file.name + ".tmp")
        tmp.write_text(json.dumps({"account": self.account, "uidvalidity": uidvalidity, "last_uid": last_uid,
                                   "updated": time.time()}), encoding="utf-8")
        os.replace(tmp, self.state_file)

    # ---- one poll -----------------------------------------------------------------
    def close(self) -> None:
        if self.conn is not None:
            _logout(self.conn)
            self.conn = None

    def poll_once(self) -> int:
        """Look at the mailbox once. Returns how many new messages went into the local inbox."""
        if self.ks.engaged_now():
            if not self._paused:
                self._paused = True
                self.close()
                self.audit.write("imap.paused", reason="kill switch engaged: Leash does not touch the mailbox")
                self.log("[imap] kill switch engaged: not reading the mailbox until a human re-arms it")
            return 0
        if self._paused:
            self._paused = False
            self.audit.write("imap.resumed", reason="kill switch re-armed")
            self.log("[imap] re-armed: reading the mailbox again")
        if self.conn is None:
            self.conn = imap_connect(self.s)
        conn = self.conn
        uidvalidity, uidnext, count = examine(conn, self.s.mailbox)
        st = self.state()
        if st is None or st.get("uidvalidity") != uidvalidity:
            if uidnext:
                newest = uidnext - 1
            else:
                newest = max(_ints(conn.uid("SEARCH", "UID *")[1]) or [0]) if count else 0
            why = "first start" if st is None else "UIDVALIDITY changed (the server renumbered the folder)"
            self._save(uidvalidity, newest)
            self.audit.write("imap.baseline", mailbox=self.s.mailbox, uidvalidity=uidvalidity, last_uid=newest,
                             messages_left_alone=count, reason=why,
                             note="mail already in the mailbox is never read; only mail that arrives from now on")
            self.log(f"[imap] {why}: the {count} message(s) already in {self.s.mailbox} are left alone; "
                     f"watching for new mail")
            return 0
        last = int(st.get("last_uid", 0))
        typ, data = conn.uid("SEARCH", f"UID {last + 1}:*")
        if typ != "OK":
            raise RealMailError("UID SEARCH failed")
        # "n:*" always matches the newest message, even when its UID is below n, so filter again.
        uids = sorted(u for u in set(_ints(data)) if u > last)[: self.s.max_per_poll]
        owner, delivered = self.cfg.owner_email, 0
        for uid in uids:
            if self.ks.engaged_now():
                break
            key = f"imap-{uidvalidity}-{uid:010d}.eml"
            if self.store.read(owner, key) is None:  # not already copied before a crash or restart
                raw = fetch_peek(conn, uid)
                if raw is None:
                    self.audit.write("imap.vanished", uid=uid, note="gone before it could be fetched")
                else:
                    headers = BytesHeaderParser(policy=email_policy.compat32).parsebytes(raw)
                    sender = parseaddr(str(headers.get("Return-Path", "")))[1]
                    deliver_inbound(self.store, owner, raw, mail_from=sender, via=f"imap uid {uid}", key=key)
                    self.audit.write("imap.fetched", key, uid=uid, uidvalidity=uidvalidity, bytes=len(raw),
                                     sha256=hashlib.sha256(raw).hexdigest(), peek=True)
                    self.log(f"[imap] new mail: UID {uid} ({len(raw)} bytes) -> local inbox")
                    delivered += 1
            self._save(uidvalidity, uid)
        return delivered

    # ---- the loop -------------------------------------------------------------------
    def run(self) -> None:
        delay = self.s.poll_seconds
        while not self._stop.is_set():
            wait = self.s.poll_seconds
            try:
                self.poll_once()
                delay = self.s.poll_seconds
            except Exception as e:  # network down, login refused...: report (redacted), back off, try again
                self.close()
                err = redact(f"{type(e).__name__}: {e}", self.s.secrets())[:300]
                self.audit.write("imap.error", error=err, retry_in_s=delay)
                self.log(f"[imap] {err}; trying again in {delay:.0f}s")
                wait, delay = delay, min(delay * 2, 600.0)
            self._stop.wait(wait)

    def start(self) -> None:
        self.thread = threading.Thread(target=self.run, daemon=True, name="imap-poller")
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self.thread is not None:
            self.thread.join(timeout=5)
        self.close()


# ---- `leash doctor --real` -------------------------------------------------------------
def smtp_login(s: RealSettings) -> str:
    """Log in to the SMTP server and leave. Sends nothing. Returns how the connection was encrypted."""
    conn, tls = _smtp_open(s, s.timeout)
    with conn:
        conn.login(s.smtp_user, s.smtp_password)
    return tls


def check_logins(cfg: Config) -> list[tuple[str, bool, str]]:
    """Rows for `leash doctor --real`. Names settings and hosts, never a password."""
    s = RealSettings.from_env(cfg)
    rows: list[tuple[str, bool, str]] = [
        ("real-inbox mode", True, "send: replies are SENT after the undo window" if s.send
         else "drafts: replies are saved as drafts, nothing is sent"),
        ("owner", bool(cfg.owner_email), mask(cfg.owner_email) if cfg.owner_email else "unknown (set LEASH_IMAP_USER)"),
        ("reply domains", True, ", ".join(cfg.real_send_domains) or "none")]
    bad = s.problems()
    if bad:
        return rows + [("real-inbox settings", False, p) for p in bad]
    name = f"IMAP login ({s.imap_host}:{s.imap_port})"
    try:
        conn = imap_connect(s)
        try:
            _, _, count = examine(conn, s.mailbox)
            drafts = s.drafts_folder or find_drafts_folder(conn)
        finally:
            _logout(conn)
        rows.append((name, True, f"logged in as {mask(s.user)}; {s.mailbox} opened read-only ({count} messages, none read)"))
        rows.append(("Drafts folder", True, drafts))
    except Exception as e:
        rows.append((name, False, redact(f"{type(e).__name__}: {e}", s.secrets())[:200]))
    if s.smtp_host:
        name = f"SMTP login ({s.smtp_host}:{s.smtp_port})"
        try:
            rows.append((name, True, f"logged in over {smtp_login(s)}; nothing sent"))
        except Exception as e:
            rows.append((name, False, redact(f"{type(e).__name__}: {e}", s.secrets())[:200]))
    else:
        rows.append(("SMTP login", True, "not set (only needed for send mode)"))
    if s.caldav_url:
        name = f"CalDAV login ({s.caldav_where})"
        try:
            cal = s.calendar(cfg)
            status, _ = cal._req("PROPFIND", cal.base, b"", {"Depth": "0"})
            ok = status in (200, 207)
            rows.append((name, ok, "logged in; calendar found" if ok else f"HTTP {status} (check the URL and the login)"))
        except Exception as e:
            rows.append((name, False, redact(f"{type(e).__name__}: {e}", s.secrets())[:200]))
    else:
        rows.append(("calendar", True, "the local sandbox calendar"))
    return rows
