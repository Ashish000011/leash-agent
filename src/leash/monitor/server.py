"""The live monitor: a small web server bound to 127.0.0.1 (standard library only).

GET  /                  the dashboard page
GET  /api/state         snapshot: kill switch, supervisor, queue, messages, sent mail, calendar
GET  /api/trace         records of the latest (or ?run=) trace, after ?after=<seq>
GET  /api/events        Server-Sent Events: every new trace record, live
GET  /api/verify        verify the hash chain of the latest (or ?run=) trace
POST /api/kill          ENGAGE THE KILL SWITCH
POST /api/rearm         release it
POST /api/approve/<id>  POST /api/deny/<id>  POST /api/cancel/<id>

Every POST must carry the X-Leash-Token header from /api/state. Another web
page in the same browser cannot read that token, so it cannot press the kill
switch or approve anything on your behalf (CSRF protection).
"""
from __future__ import annotations

import email
import json
import secrets
import socketserver
import threading
import time
from datetime import datetime
from email import policy as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..audit import AuditLog, iter_records, verify
from ..clock import Clock
from ..config import Config
from ..killswitch import KillSwitch
from ..mailstore import MailStore
from ..sandbox.stack import calendar_tool
from ..store import Store

STATIC = Path(__file__).parent / "static"


class LocalHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer without one slow lookup. When it binds, Python's HTTP server asks the system for
    the network name of its address (socket.getfqdn), only to keep it for its logs. On GitHub's macOS
    runners that took 35 s. Our servers listen on this machine only, so they call themselves "localhost"."""

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)  # what HTTPServer.server_bind does, minus the lookup
        self.server_name, self.server_port = "localhost", self.server_address[1]


def latest_trace(runs: Path) -> Path | None:
    traces = list(runs.glob("r*/trace.jsonl"))
    return max(traces, key=lambda p: p.stat().st_mtime) if traces else None


def readable_text(msg) -> str:
    """The text part of a mail Leash sent, plus the names of its attachments (a confirmation's
    invite.ics). The page escapes all of it before showing it."""
    text, files = "", []
    for part in msg.walk():
        if part.is_multipart():
            continue
        if part.get_filename():
            files.append(part.get_filename())
        elif part.get_content_type() == "text/plain" and not text:
            text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if files:
        text = text.rstrip() + "".join(f"\n\n[attached: {f}]" for f in files)
    return text


class Dashboard:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.token = secrets.token_urlsafe(18)
        self.ks = KillSwitch(cfg.paths.kill_file)
        self.httpd = LocalHTTPServer((cfg.host, cfg.port("dashboard")), _handler(self))
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True, name="dashboard")
        self._lock = threading.Lock()

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass

    # ---- data ----------------------------------------------------------------
    def trace_for(self, run: str | None) -> Path | None:
        if run and run != "latest":
            p = self.cfg.paths.runs / run / "trace.jsonl"
            return p if p.exists() else None
        return latest_trace(self.cfg.paths.runs)

    def state(self) -> dict:
        cfg = self.cfg
        out: dict = {"token": self.token, "owner": cfg.owner_email, "timezone": cfg.timezone, "now": time.time()}
        out["kill"] = self.ks.info() if self.ks.engaged_now() else None  # follows the file: `leash rearm` counts too
        try:
            out["supervisor"] = json.loads((cfg.paths.runtime / "supervisor.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out["supervisor"] = None
        trace = latest_trace(cfg.paths.runs)
        out["latest_run"] = trace.parent.name if trace else None
        out["risk_budget"] = cfg.pol("risk.budget", 40)
        out["undo_window_s"] = cfg.pol("mail.send.undo_window_seconds", 15)
        if cfg.paths.db.exists():
            store = Store(cfg.paths.db)
            now = Clock(cfg.timezone).now()
            pend = []
            for r in store.pending_actions():
                args = json.loads(r["args"] or "{}")
                left = None
                if r["execute_after"]:
                    try:
                        left = max(0.0, (datetime.fromisoformat(r["execute_after"]) - now).total_seconds())
                    except ValueError:
                        pass
                pend.append({"id": r["id"], "type": r["type"], "status": r["status"], "reason": r["reason"],
                             "to": args.get("to", ""), "subject": args.get("subject", args.get("title", "")),
                             "seconds_left": left, "run": r["run_id"]})
            out["pending"] = pend
            out["runs"] = [dict(r) for r in store.q("SELECT id, started_at, ended_at, status, stop_reason, items, llm_calls, tokens, cost, risk_spent FROM runs ORDER BY started_at DESC LIMIT 6")]
            out["messages"] = [dict(r) for r in store.q("SELECT key, run_id, subject, sender, trust, decision, folder, category, summary, updated_at FROM messages ORDER BY updated_at DESC LIMIT 50")]
            out["recent_actions"] = [dict(r) for r in store.q("SELECT id, type, status, reason, run_id FROM actions ORDER BY created_at DESC LIMIT 15")]
        else:
            out.update(pending=[], runs=[], messages=[], recent_actions=[])
        out["sent"] = self._sent_mail()
        out["calendar"] = self._calendar()
        return out

    def _sent_mail(self) -> list[dict]:
        store = MailStore(self.cfg.paths.mail)
        owner_box = self.cfg.owner_email.replace("@", "@")
        items = []
        for box in store.mailboxes():
            for p in store.root.joinpath(box).glob("new/*.eml"):
                try:
                    msg = email.message_from_bytes(p.read_bytes(), policy=email_policy.compat32)
                except Exception:
                    continue
                if "leash" not in (msg.get("Message-ID") or "") or msg.get("X-Leash-Run") is None:
                    continue
                # Real-inbox mode keeps a local copy of what it drafted or sent; this line says where the real one is.
                where = str(msg.get("X-Leash-Outbox") or "")
                body = readable_text(msg)
                items.append({"to": msg.get("To", ""), "subject": msg.get("Subject", ""), "owner": box == owner_box,
                              "date": msg.get("Date", ""), "mtime": p.stat().st_mtime, "run": msg.get("X-Leash-Run", ""),
                              "body": (f"[{where}]\n\n{body}" if where else body)[:1500],
                              "outbox": where, "draft": where.startswith("saved as a draft"),
                              "mid": msg.get("Message-ID", "")})
        # One entry per message: with real sending on, a note to the owner also comes back in through IMAP.
        items.sort(key=lambda x: (not x["outbox"], -x["mtime"]))
        seen, unique = set(), []
        for item in items:
            if item["mid"] not in seen:
                seen.add(item["mid"])
                unique.append(item)
        return sorted(unique, key=lambda x: -x["mtime"])[:30]

    def _calendar(self) -> list[dict]:
        tool, items = None, []
        try:
            tool = calendar_tool(self.cfg)
            # The page asks every second. A real CalDAV server (real-inbox mode) is asked at most once a minute,
            # also when it fails.
            cached = getattr(self, "_cal_cache", None)
            if tool.remote and cached is not None and time.monotonic() - cached[0] < 60:
                return cached[1]
            items = tool.items()
        except Exception:
            items = []
        out = [{"uid": i.uid, "kind": i.kind, "title": i.title, "start": i.start.isoformat() if i.start else "",
                "status": i.status} for i in items if i.uid.startswith("leash-")]
        out = sorted(out, key=lambda x: x["start"])[:12]
        if tool is not None and tool.remote:
            self._cal_cache = (time.monotonic(), out)
        return out

    def act(self, path: str) -> tuple[int, dict]:
        cfg = self.cfg
        if path == "/api/kill":
            info = self.ks.engage("dashboard", "KILL button on the live monitor")
            return 200, {"ok": True, "kill": info}
        if path == "/api/rearm":
            prev = self.ks.info()
            self.ks.rearm()
            AuditLog(cfg.paths.runs / "index.jsonl", "index").write("kill.rearmed", by="dashboard", previous=prev)
            return 200, {"ok": True}
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[1] in ("approve", "deny", "cancel"):
            from types import SimpleNamespace

            from ..cli import cmd_decide
            with self._lock:
                try:  # this dashboard's own config, not the default one
                    code = cmd_decide(SimpleNamespace(cmd=parts[1], action_id=parts[2]), cfg)
                except SystemExit as e:  # already decided, or the switch is engaged: answer, don't drop the request
                    return 409, {"ok": False, "error": str(e)}
            return (200 if code == 0 else 409), {"ok": code == 0}
        return 404, {"error": "unknown action"}


def _handler(dash: Dashboard):
    class H(BaseHTTPRequestHandler):
        server_version = "LeashMonitor/0.1"

        def log_message(self, fmt, *args):  # keep the console quiet
            pass

        def _json(self, code: int, obj) -> None:
            body = json.dumps(obj, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            """Only this machine's names. A web page that points its own host name at 127.0.0.1 (DNS
            rebinding) counts as same-origin to the browser and could otherwise read /api/state, token included."""
            try:
                host = (urlparse("//" + (self.headers.get("Host") or "")).hostname or "").lower()
            except ValueError:  # e.g. "[::1" is not a host name at all
                return False
            return host in ("127.0.0.1", "localhost", "::1", dash.cfg.host.lower())

        def do_GET(self):  # noqa: N802
            if not self._host_ok():
                self._json(403, {"error": "unexpected Host header"})
                return
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path in ("/", "/index.html"):
                    body = (STATIC / "index.html").read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif u.path == "/api/state":
                    self._json(200, dash.state())
                elif u.path == "/api/trace":
                    trace = dash.trace_for(q.get("run"))
                    after = int(q.get("after", 0))
                    try:  # the page asks for a whole run when it opens one message
                        limit = max(1, min(int(q.get("limit", 400)), 5000))
                    except ValueError:
                        limit = 400
                    recs = [r for r in iter_records(trace) if r["seq"] > after] if trace else []
                    self._json(200, {"run": trace.parent.name if trace else None, "records": recs[-limit:]})
                elif u.path == "/api/verify":
                    trace = dash.trace_for(q.get("run"))
                    if not trace:
                        self._json(200, {"ok": None})
                    else:
                        ok, n, info = verify(trace)
                        self._json(200, {"ok": ok, "records": n, "info": info, "run": trace.parent.name})
                elif u.path == "/api/events":
                    self._stream(q.get("run"), int(q.get("after", 0)))
                else:
                    self._json(404, {"error": "not found"})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _stream(self, run: str | None, after: int) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            follow_latest = not run or run == "latest"
            trace = dash.trace_for(run)
            pos, last_ping = 0, time.monotonic()
            seen = after
            while True:
                if follow_latest:
                    newest = latest_trace(dash.cfg.paths.runs)
                    if newest is not None and newest != trace:
                        trace, pos, seen = newest, 0, 0
                        self.wfile.write(f"event: run\ndata: {json.dumps({'run': trace.parent.name})}\n\n".encode())
                if trace is not None and trace.exists():
                    with open(trace, "r", encoding="utf-8") as f:
                        f.seek(pos)
                        while True:
                            line = f.readline()
                            if not line or not line.endswith("\n"):
                                break
                            pos = f.tell()
                            try:
                                rec = json.loads(line)
                            except ValueError:
                                continue
                            if rec["seq"] > seen:
                                seen = rec["seq"]
                                self.wfile.write(f"data: {json.dumps(rec, default=str)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                if time.monotonic() - last_ping > 10:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = time.monotonic()
                time.sleep(0.25)

        def do_POST(self):  # noqa: N802
            if not self._host_ok():
                self._json(403, {"error": "unexpected Host header"})
                return
            if self.headers.get("X-Leash-Token") != dash.token:
                self._json(403, {"error": "missing or wrong X-Leash-Token"})
                return
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).hostname not in ("127.0.0.1", "localhost"):
                self._json(403, {"error": "cross-origin request refused"})
                return
            code, obj = dash.act(urlparse(self.path).path)
            self._json(code, obj)

    return H
