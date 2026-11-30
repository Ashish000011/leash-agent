"""Real-inbox mode (`leash up --real`) against a fake IMAP server and a fake SMTP server.

imaplib.IMAP4_SSL and smtplib.SMTP / SMTP_SSL are replaced by fakes for every test here, so nothing
touches the network or a real mailbox. The fake IMAP server keeps its folders the way a real one does,
records every command, and fails the test if Leash ever sends one that would change the owner's mail.
"""
import imaplib
import json
import re
import smtplib
import socket
import threading
import time
from datetime import datetime, timedelta
from email import message_from_bytes
from email import policy as email_policy
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from leash import realmail
from leash.agent.context import ItemCtx, parse_raw_message, resolve
from leash.agent.planner import act
from leash.audit import iter_records, verify
from leash.clock import Clock
from leash.config import Config
from leash.killswitch import KillSwitch
from leash.mailstore import MailStore
from leash.models import Brief
from leash.monitor.server import Dashboard
from leash.realmail import ImapPoller, RealMailError, RealSettings
from leash.safety.firewall import inspect_message
from leash.scheduling import Slot
from leash.tools.mail import MailTool

ROOT = Path(__file__).resolve().parents[1]
OWNER = "me@example.com"
SECRET = "fake-app-pass-7Kq2Lm9X"  # what a leaked password would look like; not a real one
DRAFTS = "[Gmail]/Drafts"


def _unq(s) -> str:
    s = s.decode() if isinstance(s, bytes) else str(s)
    if len(s) >= 2 and s[0] == s[-1] == '"':
        s = re.sub(r"\\(.)", r"\1", s[1:-1])
    return s


class FakeAccount:
    """The server side: folders of {uid: [bytes, flags]}, shared by every connection, like a real server."""

    def __init__(self):
        self.password = SECRET
        self.uidvalidity = 7001
        self.folders = {"INBOX": {}, DRAFTS: {}, "[Gmail]/Sent Mail": {}}
        self.next_uid = {name: 1 for name in self.folders}
        self.special = {DRAFTS: "\\Drafts", "[Gmail]/Sent Mail": "\\Sent"}
        self.log: list[tuple[str, tuple]] = []  # every command: (verb, args)
        self.connections: list[dict] = []
        self.chatty_errors = False  # a server whose error text repeats what it was sent

    def add(self, folder: str, raw: bytes, flags=()) -> int:
        uid = self.next_uid.setdefault(folder, 1)
        self.next_uid[folder] += 1
        self.folders.setdefault(folder, {})[uid] = [raw, set(flags)]
        return uid

    def snapshot(self, folder: str = "INBOX") -> dict:
        return {uid: (raw, frozenset(flags)) for uid, (raw, flags) in self.folders[folder].items()}

    def verbs(self) -> list[str]:
        return [v for v, _ in self.log]


class FakeIMAP:
    """Stands in for imaplib.IMAP4_SSL: the same method names, arguments and return shapes."""
    account: FakeAccount

    def __init__(self, host, port=993, *, ssl_context=None, timeout=None):
        self.a = type(self).account
        self.a.connections.append({"host": host, "port": port, "tls": ssl_context is not None, "timeout": timeout})
        self.selected = None
        self._resp: dict = {}

    def _rec(self, verb, *args):
        self.a.log.append((verb, args))

    def login(self, user, password):
        self._rec("LOGIN", user)  # the fake never records a password either
        if password != self.a.password:
            text = f"[AUTHENTICATIONFAILED] {user} {password} rejected" if self.a.chatty_errors else "[AUTHENTICATIONFAILED] Invalid credentials"
            raise imaplib.IMAP4.error(text)
        return "OK", [b"LOGIN completed"]

    def select(self, mailbox="INBOX", readonly=False):
        name = _unq(mailbox)
        self._rec("EXAMINE" if readonly else "SELECT", name)
        if name not in self.a.folders:
            return "NO", [b"no such folder"]
        self.selected = name
        self._resp = {"UIDVALIDITY": [str(self.a.uidvalidity).encode()],
                      "UIDNEXT": [str(self.a.next_uid[name]).encode()]}
        return "OK", [str(len(self.a.folders[name])).encode()]

    def response(self, code):
        return code, self._resp.pop(code, [None])

    def uid(self, command, *args):
        command = command.upper()
        self._rec("UID " + command, *args)
        box = self.a.folders[self.selected]
        if command == "SEARCH":
            crit = " ".join(a for a in args if a)
            if crit == "UID *":
                found = [max(box)] if box else []
            elif m := re.fullmatch(r"UID (\d+):\*", crit):
                # RFC 3501: "n:*" always includes the newest message, even when its UID is below n
                found = [u for u in box if u >= int(m.group(1))] or ([max(box)] if box else [])
            elif m := re.fullmatch(r'HEADER Message-ID (".*")', crit):
                want = _unq(m.group(1)).encode()
                found = [u for u, (raw, _) in box.items() if want in raw]
            else:
                raise AssertionError(f"unexpected SEARCH {crit!r}")
            return "OK", [" ".join(map(str, sorted(found))).encode()]
        if command == "FETCH":
            uid, what = int(args[0]), args[1]
            if uid not in box:
                return "OK", [None]
            raw, flags = box[uid]
            if "PEEK" not in what.upper():
                flags.add("\\Seen")  # what a server does on a plain BODY[] or RFC822 fetch
            return "OK", [(f"1 (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        raise AssertionError(f"Leash must never send UID {command}")

    def list(self, directory='""', pattern="*"):
        self._rec("LIST")
        lines = []
        for name in self.a.folders:
            flags = "\\HasNoChildren" + (" " + self.a.special[name] if name in self.a.special else "")
            lines.append(f'({flags}) "/" "{name}"'.encode())
        return "OK", lines

    def append(self, mailbox, flags, date_time, message):
        name = _unq(mailbox)
        self._rec("APPEND", name, flags)
        if name not in self.a.folders:
            return "NO", [b"[TRYCREATE] no such folder"]
        uid = self.a.add(name, imaplib.MapCRLF.sub(b"\r\n", message), (flags or "").strip("()").split())
        return "OK", [f"[APPENDUID {self.a.uidvalidity} {uid}] (Success)".encode()]

    def noop(self):
        self._rec("NOOP")
        return "OK", [b""]

    def logout(self):
        self._rec("LOGOUT")
        return "BYE", [b"LOGOUT"]

    def _forbidden(self, *args, **kw):
        raise AssertionError("Leash tried to change or remove the owner's mail")

    store = copy = move = expunge = delete = rename = create = close = subscribe = _forbidden


class FakeSMTP:
    """Stands in for smtplib.SMTP: records the handshake, refuses a login before TLS."""
    instances: list = []

    def __init__(self, host, port, local_hostname=None, timeout=None, context=None):
        self.host, self.port, self.calls, self.tls, self.sent = host, port, [], False, []
        type(self).instances.append(self)

    def ehlo(self, name=""):
        self.calls.append("ehlo")

    def starttls(self, context=None):
        self.calls.append("starttls")
        self.tls = context is not None

    def login(self, user, password):
        self.calls.append("login")
        assert self.tls, "logged in before the connection was encrypted"
        if password != SECRET:
            raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")

    def send_message(self, msg):
        self.calls.append("send")
        self.sent.append(msg)
        return {}

    def close(self):
        self.calls.append("close")

    def quit(self):
        self.calls.append("quit")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.quit()


class FakeSMTP_SSL(FakeSMTP):  # noqa: N801 (named like smtplib's)
    def __init__(self, host, port, local_hostname=None, timeout=None, context=None):
        super().__init__(host, port, local_hostname, timeout, context)
        self.tls = context is not None


class NoSMTP:
    def __init__(self, *a, **kw):
        raise AssertionError("drafts mode must not open an SMTP connection")


@pytest.fixture()
def account(monkeypatch):
    a = FakeAccount()
    FakeIMAP.account = a
    FakeSMTP.instances = []
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(smtplib, "SMTP", NoSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", NoSMTP)
    monkeypatch.setenv("LEASH_IMAP_HOST", "imap.mail.example")
    monkeypatch.setenv("LEASH_IMAP_USER", OWNER)
    monkeypatch.setenv("LEASH_IMAP_PASSWORD", SECRET)
    for name in ("LEASH_IMAP_PORT", "LEASH_REAL_SEND", "LEASH_REAL_SMTP_HOST", "LEASH_REAL_SMTP_PORT",
                 "LEASH_REAL_SMTP_USER", "LEASH_REAL_SMTP_PASSWORD", "LEASH_CALDAV_URL", "LEASH_CALDAV_USER",
                 "LEASH_CALDAV_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    return a


@pytest.fixture()
def rcfg(account, tmp_path):
    return Config(root=ROOT, runtime=tmp_path / "runtime", port_offset=650, real=True)


def _mail(subject: str, sender: str = "Priya Nair <priya@example.com>", body: str = "Can we meet?") -> bytes:
    m = EmailMessage()
    m["Return-Path"] = "<" + sender.split("<")[-1].strip(">") + ">"
    m["From"] = sender
    m["To"] = OWNER
    m["Subject"] = subject
    m["Message-ID"] = make_msgid(domain="example.com")
    m.set_content(body)
    return m.as_bytes()


def _poller(c: Config, logs: list | None = None) -> ImapPoller:
    return ImapPoller(c, RealSettings.from_env(c), log=logs.append if logs is not None else (lambda _m: None))


def _subjects(c: Config) -> list[str]:
    store = MailStore(c.paths.mail)
    return sorted(str(message_from_bytes(p.read_bytes())["Subject"]) for p in store.all_messages(c.owner_email))


# ---- reading ---------------------------------------------------------------------------
def test_real_mode_is_off_unless_asked_and_the_owner_is_the_imap_user(account, tmp_path, monkeypatch):
    monkeypatch.delenv("LEASH_INBOX", raising=False)
    sandbox = Config(root=ROOT, runtime=tmp_path / "s")
    assert not sandbox.real and sandbox.owner_email == "jordan@leash.test"
    real = Config(root=ROOT, runtime=tmp_path / "r", real=True)
    assert real.owner_email == OWNER and real.owner_name == "Me"
    assert real.pol("mail.send.allowed_domains") == ["example.com"]  # the owner's domain (+ config/inbox.toml)
    assert real.contacts == []  # the sandbox's fictional contacts are not carried over


def test_first_start_leaves_old_mail_alone_and_then_reads_only_new_mail(rcfg, account):
    for i in range(3):
        account.add("INBOX", _mail(f"old {i}"), ["\\Seen"] if i else [])
    p = _poller(rcfg)
    assert p.poll_once() == 0
    assert MailStore(rcfg.paths.mail).list_new(OWNER) == []
    assert p.state()["last_uid"] == 3 and p.state()["uidvalidity"] == 7001
    account.add("INBOX", _mail("new one"))
    assert p.poll_once() == 1
    assert p.poll_once() == 0  # nothing new, so nothing twice
    assert _subjects(rcfg) == ["new one"]
    [key] = MailStore(rcfg.paths.mail).list_new(OWNER)
    assert key == "imap-7001-0000000004.eml"
    stored = MailStore(rcfg.paths.mail).read(OWNER, key)
    assert stored.startswith(b"X-Leash-Fetched: imap uid 4 ")  # delivered through the sandbox's own path
    assert b"X-Leash-Envelope-From: priya@example.com" in stored
    fetched = [args[0] for verb, args in account.log if verb == "UID FETCH"]
    assert fetched == ["4"]  # the three old messages were never even fetched
    # The trace says so too.
    records = list(iter_records(rcfg.paths.runs / "imap.jsonl"))
    assert [r["type"] for r in records] == ["imap.baseline", "imap.fetched"]
    assert records[0]["data"]["messages_left_alone"] == 3


def test_a_restart_neither_repeats_nor_skips_a_message(rcfg, account):
    account.add("INBOX", _mail("before Leash started"))
    _poller(rcfg).poll_once()
    account.add("INBOX", _mail("A"))
    p1 = _poller(rcfg)
    assert p1.poll_once() == 1
    p1.close()
    account.add("INBOX", _mail("B"))
    assert _poller(rcfg).poll_once() == 1  # a new process, the same runtime folder
    # A crash after the copy but before the UID was saved: the next start finds the copy, no repeat.
    uid_c = account.add("INBOX", _mail("C"))
    p3 = _poller(rcfg)

    def power_cut(*_a):
        raise OSError("power cut")

    p3._save = power_cut
    with pytest.raises(OSError):
        p3.poll_once()
    p4 = _poller(rcfg)
    assert p4.poll_once() == 0
    assert p4.state()["last_uid"] == uid_c
    assert _subjects(rcfg) == ["A", "B", "C"]


def test_a_new_uidvalidity_starts_over_from_the_newest_message(rcfg, account):
    p = _poller(rcfg)
    p.poll_once()
    account.add("INBOX", _mail("renumbered"))
    account.uidvalidity += 1  # the server rebuilt the folder: old UIDs mean nothing now
    assert p.poll_once() == 0
    assert p.state()["uidvalidity"] == 7002 and p.state()["last_uid"] == 1
    account.add("INBOX", _mail("after"))
    assert p.poll_once() == 1 and _subjects(rcfg) == ["after"]


def test_reading_never_marks_moves_or_deletes_the_owners_mail(rcfg, account):
    account.add("INBOX", _mail("old, unread"))
    account.add("INBOX", _mail("old, read"), ["\\Seen"])
    p = _poller(rcfg)
    p.poll_once()
    account.add("INBOX", _mail("new, unread"))
    account.add("INBOX", _mail("new, flagged"), ["\\Flagged"])
    before = account.snapshot()
    assert p.poll_once() == 2
    p.poll_once()
    p.close()
    assert account.snapshot() == before  # same messages, same bytes, same flags (still unread)
    assert set(account.verbs()) <= {"LOGIN", "EXAMINE", "UID SEARCH", "UID FETCH", "LOGOUT"}
    assert "SELECT" not in account.verbs()  # the inbox is only ever opened read-only
    assert all(args[1] == "(BODY.PEEK[])" for verb, args in account.log if verb == "UID FETCH")
    assert all(c["tls"] and c["port"] == 993 for c in account.connections)


def test_the_kill_switch_stops_the_poller_touching_the_mailbox(rcfg, account):
    p = _poller(rcfg)
    p.poll_once()
    ks = KillSwitch(rcfg.paths.kill_file)
    ks.engage("test", "stop everything")
    account.add("INBOX", _mail("while killed"))
    n = len(account.log)
    assert p.poll_once() == 0 and p.poll_once() == 0
    assert account.verbs()[n:] == ["LOGOUT"]  # it only closed its connection
    ks.rearm()
    assert p.poll_once() == 1  # nothing lost: the mail that came during the kill is read after the re-arm


# ---- drafts -------------------------------------------------------------------------------
def _confirm_reply(c: Config):
    """A confirmation with its invite.ics, built by the same code a run uses."""
    m = EmailMessage()
    m["From"] = "Priya Nair <priya@example.com>"
    m["To"] = c.owner_email
    m["Subject"] = "Sync"
    m["Date"] = "Mon, 30 Nov 2026 10:00:00 +0530"
    m["Message-ID"] = "<m1@example.com>"
    m.set_content("Can we meet?")
    ins = inspect_message(m.as_bytes(), "k1", contacts=c.contacts, owner_email=c.owner_email)
    brief = Brief("meeting_request", "wants to meet", True, "Sync", 30, [], False, "", [], [], [], [], [], 0.9, "test")
    item = ItemCtx("k1", ins, brief, ins.trust, ins.message_id, False)
    start = datetime(2026, 12, 2, 14, 0, tzinfo=ZoneInfo(c.timezone))
    item.slots = {"slot#1": Slot("slot#1", start, start + timedelta(minutes=30), "FREE")}
    item.recipients = {"@owner": c.owner_email, "@sender": ins.sender_addr}
    clock = Clock(c.timezone, datetime(2026, 11, 30, 9, 0, tzinfo=ZoneInfo(c.timezone)))
    action, why = resolve(act(type="mail.reply", to="@sender", template="confirm", slot="slot#1"), item, c, clock, "r1")
    assert action, why
    return action


def test_a_reply_becomes_a_draft_in_the_drafts_folder_with_its_invite(rcfg, account):
    account.add("INBOX", _mail("untouched"))
    inbox_before = account.snapshot()
    action = _confirm_reply(rcfg)
    mail = MailTool(rcfg, MailStore(rcfg.paths.mail))
    res = mail.send(parse_raw_message(action.args["raw"]))
    assert res["mode"] == "draft" and DRAFTS in res["where"]
    assert mail.delivered("priya@example.com", action.args["message_id"])  # read back from the Drafts folder
    [(raw, flags)] = account.folders[DRAFTS].values()
    assert flags == {"\\Draft", "\\Seen"}
    draft = message_from_bytes(raw, policy=email_policy.default)
    assert draft["To"] == "priya@example.com" and draft["From"].addresses[0].addr_spec == OWNER
    assert draft["Message-ID"] == action.args["message_id"]
    assert "tentative hold" in draft.get_body(("plain",)).get_content()
    [ics] = [p for p in draft.iter_attachments() if p.get_content_type() == "text/calendar"]
    assert ics.get_filename() == "invite.ics" and "BEGIN:VEVENT" in ics.get_content()
    assert ("APPEND", (DRAFTS, "(\\Draft \\Seen)")) in account.log
    assert [v for v, args in account.log if v == "APPEND" and args[0] != DRAFTS] == []
    assert account.snapshot() == inbox_before  # the inbox did not change
    # The dashboard still lists it, and says it is a draft.
    [shown] = Dashboard._sent_mail(SimpleNamespace(cfg=rcfg))
    assert shown["to"] == "priya@example.com" and shown["draft"] is True
    assert shown["body"].startswith(f"[saved as a draft in {DRAFTS}; nothing was sent]")


def test_the_drafts_folder_is_found_by_its_special_use_flag(account):
    conn = FakeIMAP("imap.mail.example")
    assert realmail.find_drafts_folder(conn) == DRAFTS
    # A German Gmail: the folder has another name, but the same \Drafts flag.
    account.folders = {"INBOX": {}, "[Gmail]/Entw&APw-rfe": {}, "Archiv": {}}
    account.special = {"[Gmail]/Entw&APw-rfe": "\\Drafts"}
    assert realmail.find_drafts_folder(conn) == "[Gmail]/Entw&APw-rfe"
    account.special = {}  # a server without RFC 6154 flags
    account.folders = {"INBOX": {}, "INBOX.Drafts": {}}
    assert realmail.find_drafts_folder(conn) == "INBOX.Drafts"
    account.folders = {"INBOX": {}}
    assert realmail.find_drafts_folder(conn) == "Drafts"


# ---- send mode (opt-in) ------------------------------------------------------------------------
def _send_env(monkeypatch, port: str, send: bool = True):
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP_SSL)
    monkeypatch.setenv("LEASH_REAL_SMTP_HOST", "smtp.mail.example")
    monkeypatch.setenv("LEASH_REAL_SMTP_PORT", port)
    if send:
        monkeypatch.setenv("LEASH_REAL_SEND", "1")


def test_smtp_settings_alone_never_turn_on_sending(rcfg, account, monkeypatch):
    _send_env(monkeypatch, "465", send=False)
    res = MailTool(rcfg, MailStore(rcfg.paths.mail)).send(parse_raw_message(_confirm_reply(rcfg).args["raw"]))
    assert res["mode"] == "draft" and FakeSMTP.instances == []


def test_send_mode_logs_in_over_implicit_tls_on_465(rcfg, account, monkeypatch):
    _send_env(monkeypatch, "465")
    action = _confirm_reply(rcfg)
    mail = MailTool(rcfg, MailStore(rcfg.paths.mail))
    res = mail.send(parse_raw_message(action.args["raw"]))
    [smtp] = FakeSMTP.instances
    assert isinstance(smtp, FakeSMTP_SSL) and smtp.tls and (smtp.host, smtp.port) == ("smtp.mail.example", 465)
    assert smtp.calls[:2] == ["login", "send"]
    assert res["mode"] == "sent" and "implicit TLS" in res["where"]
    assert mail.delivered("priya@example.com", action.args["message_id"])
    assert account.folders[DRAFTS] == {}  # sent, not drafted
    [sent] = smtp.sent
    assert any(p.get_content_type() == "text/calendar" for p in sent.iter_attachments())


def test_send_mode_uses_starttls_on_587_and_never_logs_in_without_it(rcfg, account, monkeypatch):
    _send_env(monkeypatch, "587")
    mail = MailTool(rcfg, MailStore(rcfg.paths.mail))
    mail.send(parse_raw_message(_confirm_reply(rcfg).args["raw"]))
    [smtp] = FakeSMTP.instances
    assert type(smtp) is FakeSMTP and smtp.calls[:5] == ["ehlo", "starttls", "ehlo", "login", "send"]

    def no_tls(self, context=None):
        raise smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")

    monkeypatch.setattr(FakeSMTP, "starttls", no_tls)
    with pytest.raises(RealMailError):
        mail.send(parse_raw_message(_confirm_reply(rcfg).args["raw"]))
    assert "login" not in FakeSMTP.instances[-1].calls


# ---- no secret anywhere ------------------------------------------------------------------------------
def test_errors_are_reported_without_the_password(rcfg, account):
    account.chatty_errors = True  # the server echoes what it was sent, password included
    account.password = "something-else"
    logs: list[str] = []
    p = _poller(rcfg, logs)
    p.start()
    deadline = time.monotonic() + 5
    while not any("trying again" in line for line in logs) and time.monotonic() < deadline:
        time.sleep(0.02)
    p.stop()
    assert any("[redacted]" in line for line in logs), logs
    with pytest.raises(RealMailError) as err:
        MailTool(rcfg, MailStore(rcfg.paths.mail)).send(parse_raw_message(_confirm_reply(rcfg).args["raw"]))
    assert "[redacted]" in str(err.value) and SECRET not in str(err.value)
    assert SECRET not in repr(RealSettings.from_env(rcfg))
    rows = realmail.check_logins(rcfg)  # what `leash doctor --real` prints
    assert any(not ok for _, ok, _ in rows)
    _no_secret_in(rcfg, logs + [json.dumps(rows)])


def _no_secret_in(c: Config, texts: list[str]) -> None:
    for text in texts:
        assert SECRET not in text
    for path in c.paths.runtime.rglob("*"):
        if path.is_file():
            assert SECRET.encode() not in path.read_bytes(), path
    ns = SimpleNamespace(cfg=c, token="t", ks=KillSwitch(c.paths.kill_file))
    ns._sent_mail = lambda: Dashboard._sent_mail(ns)
    ns._calendar = lambda: []
    assert SECRET not in json.dumps(Dashboard.state(ns), default=str)  # the dashboard API


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_a_whole_real_inbox_run_in_drafts_mode(account, tmp_path, monkeypatch, capsys):
    """Mail arrives over IMAP, the usual pipeline handles it, and the reply and the digest end up as
    drafts. Nothing is sent, the inbox is unchanged, and the password appears nowhere."""
    from leash.agent.run import Runner
    from leash.demo import demo_messages
    from leash.sandbox.stack import SandboxStack
    for name in ("smtp", "caldav", "web", "dashboard"):  # free ports: never another stack's
        monkeypatch.setenv(f"LEASH_{name.upper()}_PORT", str(_free_port()))
    c = Config(root=ROOT, runtime=tmp_path / "runtime", real=True)
    c.policy["mail"]["send"]["undo_window_seconds"] = 1
    c.inbox["contacts"] = [{"name": "Priya Nair", "email": "priya@example.com"}]
    account.add("INBOX", _mail("an old message Leash must not read"))
    stack = SandboxStack(c, smtp=False)  # the calendar only
    stack.start()
    logs: list[str] = []
    try:
        poller = _poller(c, logs)
        poller.poll_once()
        clock = Clock(c.timezone)
        request = demo_messages(c, clock)[0]  # Priya asks for a time that is free
        request.replace_header("To", OWNER)
        account.add("INBOX", request.as_bytes())
        inbox_before = account.snapshot()
        assert poller.poll_once() == 1
        res = Runner(c, trigger="test", clock=clock, on_event=lambda r: logs.append(json.dumps(r))).run_once()
    finally:
        stack.stop()
    assert res.status == "completed", res.stop_reason
    [outcome] = res.outcomes
    assert outcome.decision == "book"
    drafts = [message_from_bytes(raw, policy=email_policy.default) for raw, _ in account.folders[DRAFTS].values()]
    [reply] = [d for d in drafts if d["To"] == "priya@example.com"]
    [digest] = [d for d in drafts if d["To"] == OWNER]  # the owner's digest is a draft too
    assert any(p.get_content_type() == "text/calendar" for p in reply.iter_attachments())
    assert "Leash" in str(digest["Subject"])
    assert account.snapshot() == inbox_before
    records = list(iter_records(res.trace))
    done = [r["data"] for r in records if r["type"] == "action.done" and r["data"]["type"] in ("mail.reply", "notify.owner")]
    assert len(done) == 2 and all(d["result"]["mode"] == "draft" and d["result"]["verified"] for d in done)
    start = next(r["data"] for r in records if r["type"] == "run.start")
    assert start["owner"] == OWNER and start["policy"]["send_domains"] == ["example.com"]
    assert verify(res.trace)[0]
    _no_secret_in(c, logs + [capsys.readouterr().out])


# ---- a real CalDAV calendar (optional) ---------------------------------------------------------------
def test_a_caldav_calendar_is_used_by_its_url_and_login(rcfg, account, tmp_path, monkeypatch):
    """A local Radicale stands in for iCloud, Fastmail or Nextcloud: the remote client reads it with the
    standard REPORT query (no GET of the whole collection) and writes Leash's holds to it."""
    from leash.sandbox.calendar_server import RadicaleServer
    from leash.sandbox.stack import calendar_tool, seed_calendar
    from leash.scheduling import Scheduler, busy_blocks
    from leash.tools.calendar import CalendarTool
    port = _free_port()
    server = RadicaleServer(tmp_path / "cal", "127.0.0.1", port, tmp_path / "radicale.log")
    server.start()
    try:
        local = CalendarTool("127.0.0.1", port, "jordan", rcfg.timezone)
        local.ensure_calendar()
        seed_calendar(rcfg, local)  # four busy blocks, one of them repeating every weekday
        local.put_todo("leash-todo-1", datetime.now(ZoneInfo(rcfg.timezone)) + timedelta(days=1), "Follow up")
        assert calendar_tool(rcfg).remote is False  # not configured: the local sandbox calendar
        monkeypatch.setenv("LEASH_CALDAV_URL", f"http://127.0.0.1:{port}/jordan/calendar")
        monkeypatch.setenv("LEASH_CALDAV_USER", "jordan")
        monkeypatch.setenv("LEASH_CALDAV_PASSWORD", SECRET)
        cal = calendar_tool(rcfg)
        assert cal.remote and cal.base == f"http://127.0.0.1:{port}/jordan/calendar/"
        got = cal.items()
        assert sorted(i.uid for i in got) == sorted(i.uid for i in local.items())
        assert any(i.rrule for i in got) and any(i.kind == "VTODO" for i in got)
        window = Scheduler(rcfg, Clock(rcfg.timezone)).window()
        assert busy_blocks(got, window) == busy_blocks(local.items(), window)  # the same busy time
        start = datetime.now(ZoneInfo(rcfg.timezone)).replace(microsecond=0) + timedelta(days=5)
        cal.put_event("leash-hold-test", start, start + timedelta(minutes=30), "Sync (tentative)")
        assert cal.get("leash-hold-test").start == start
        rows = realmail.check_logins(rcfg)
        assert (f"CalDAV login (http://127.0.0.1)", True, "logged in; calendar found") in rows
        assert SECRET not in json.dumps(rows)
    finally:
        server.stop()


def test_the_dashboard_asks_a_real_calendar_server_at_most_once_a_minute(rcfg, monkeypatch):
    from leash.monitor import server
    calls = []

    class Remote:
        remote = True

        def items(self):
            calls.append(1)
            raise OSError("the calendar server is down")

    monkeypatch.setattr(server, "calendar_tool", lambda c: Remote())
    ns = SimpleNamespace(cfg=rcfg)
    assert [Dashboard._calendar(ns) for _ in range(5)] == [[]] * 5  # the page polls every second
    assert len(calls) == 1


def test_a_remote_calendar_must_use_https(rcfg, account, monkeypatch):
    from leash.tools.calendar import CalendarError, CalendarTool
    with pytest.raises(CalendarError):
        CalendarTool.from_url("http://caldav.example.com/dav/calendars/user/me/Default/", "me", SECRET, "UTC")
    assert CalendarTool.from_url("https://caldav.example.com/dav/cal/", "me", SECRET, "UTC").remote  # no request
    monkeypatch.setenv("LEASH_CALDAV_URL", "http://caldav.example.com/dav/cal/")
    [problem] = RealSettings.from_env(rcfg).problems()
    assert "LEASH_CALDAV_URL must start with https://" in problem
    monkeypatch.setenv("LEASH_CALDAV_URL", "https://caldav.example.com/dav/calendars/user/me@example.com/Default/")
    s = RealSettings.from_env(rcfg)
    assert s.problems() == [] and s.caldav_where == "https://caldav.example.com"  # the account name is not shown
    assert SECRET not in repr(s)


# ---- the commands ------------------------------------------------------------------------------------
def test_leash_up_real_runs_the_calendar_dashboard_and_poller_but_no_sandbox_mail_server(
        account, tmp_path, monkeypatch, capsys):
    import dataclasses

    from leash.cli import main
    from leash.doctor import _port_free
    from leash.supervisor import Supervisor
    ports = {name: _free_port() for name in ("smtp", "caldav", "web", "dashboard")}
    for name, port in ports.items():
        monkeypatch.setenv(f"LEASH_{name.upper()}_PORT", str(port))
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("LEASH_RUNTIME", str(runtime))
    monkeypatch.setenv("LEASH_INBOX", "sandbox")
    from_env = RealSettings.from_env.__func__
    monkeypatch.setattr(RealSettings, "from_env", classmethod(
        lambda cls, c: dataclasses.replace(from_env(cls, c), poll_seconds=0.2)))  # a test cannot wait 30 s
    account.add("INBOX", _mail("old mail"))
    seen = {}

    def wait_for(cond, seconds=15.0):
        deadline = time.monotonic() + seconds
        while not cond() and time.monotonic() < deadline:
            time.sleep(0.05)
        return cond()

    def watcher(self):  # stands in for the supervisor's loop: a worker process could not see the fake server
        seen["real"], seen["owner"] = self.cfg.real, self.cfg.owner_email
        seen["sandbox smtp running"] = not _port_free("127.0.0.1", ports["smtp"])
        seen["calendar running"] = not _port_free("127.0.0.1", ports["caldav"])
        seen["dashboard running"] = not _port_free("127.0.0.1", ports["dashboard"])
        seen["baseline"] = wait_for(lambda: (runtime / "imap-state.json").exists())
        account.add("INBOX", _mail("hello from outside"))
        seen["fetched"] = wait_for(lambda: MailStore(self.cfg.paths.mail).list_new(OWNER))

    monkeypatch.setattr(Supervisor, "loop", watcher)
    assert main(["up", "--real"]) == 0
    assert seen == {"real": True, "owner": OWNER, "sandbox smtp running": False, "calendar running": True,
                    "dashboard running": True, "baseline": True, "fetched": ["imap-7001-0000000002.eml"]}
    out = capsys.readouterr().out
    assert "drafts mode: replies are saved in your Drafts folder; nothing is sent" in out
    assert "me****@example.com" in out and OWNER not in out and SECRET not in out
    # Everything stopped (a subprocess can take a moment to let go of its port).
    assert wait_for(lambda: _port_free("127.0.0.1", ports["caldav"]) and _port_free("127.0.0.1", ports["dashboard"]))


def test_leash_up_real_refuses_to_start_without_its_settings(account, tmp_path, monkeypatch, capsys):
    from leash.cli import main
    monkeypatch.setenv("LEASH_RUNTIME", str(tmp_path / "runtime"))
    monkeypatch.setenv("LEASH_INBOX", "sandbox")  # restored after the test; main() sets it
    monkeypatch.delenv("LEASH_IMAP_PASSWORD")
    monkeypatch.setenv("LEASH_REAL_SEND", "1")
    assert main(["up", "--real"]) == 2
    out = capsys.readouterr().out
    assert "LEASH_IMAP_PASSWORD is not set" in out and "LEASH_REAL_SMTP_HOST is not set" in out
    assert not (tmp_path / "runtime" / "mail").exists()  # nothing was started


def test_leash_doctor_real_logs_in_and_prints_no_secret(account, tmp_path, monkeypatch, capsys):
    from leash.cli import main
    _send_env(monkeypatch, "587", send=False)
    monkeypatch.setenv("LEASH_RUNTIME", str(tmp_path / "runtime"))
    monkeypatch.setenv("LEASH_INBOX", "sandbox")
    main(["doctor", "--real", "--offline"])
    out = capsys.readouterr().out
    assert re.search(r"OK\s+IMAP login \(imap\.mail\.example:993\)\s+logged in as me\*\*\*\*@example\.com", out), out
    assert re.search(r"OK\s+Drafts folder\s+\[Gmail\]/Drafts", out)
    assert re.search(r"OK\s+SMTP login \(smtp\.mail\.example:587\)\s+logged in over STARTTLS; nothing sent", out)
    assert "drafts: replies are saved as drafts" in out
    assert SECRET not in out and OWNER not in out  # the address is shown masked
    assert [s.calls for s in FakeSMTP.instances] == [["ehlo", "starttls", "ehlo", "login", "quit"]]
    assert set(account.verbs()) <= {"LOGIN", "EXAMINE", "LIST", "LOGOUT"}  # nothing read, nothing changed


def test_a_worker_reads_the_same_inbox_as_its_supervisor(account, tmp_path, monkeypatch):
    import subprocess

    from leash import supervisor as sup_mod
    seen = []

    class FakePopen:
        def __init__(self, cmd, env=None, **kw):
            seen.append(env)
            self.pid, self.stdout = 4242, iter(())

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setenv("LEASH_INBOX", "real")  # a stray value in the environment...
    for real in (True, False):
        c = Config(root=ROOT, runtime=tmp_path / f"rt-{real}", port_offset=650, real=real)
        sup_mod.Supervisor(c, log=lambda _m: None)._start_worker()
    assert [env["LEASH_INBOX"] for env in seen] == ["real", "sandbox"]  # ...never makes a sandbox run real
