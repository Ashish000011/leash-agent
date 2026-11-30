"""Bugs that `leash judge` and the review around it turned up, one regression test each."""
import json
import os
import shutil
import tempfile
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from leash.agent.run import Runner
from leash.clock import Clock
from leash.config import Config
from leash.demo import deliver_demo
from leash.mailstore import MailStore
from leash.monitor.server import Dashboard
from leash.sandbox.stack import SandboxStack
from leash.supervisor import Supervisor

ROOT = Path(__file__).resolve().parents[1]


def _call(method: str, url: str, headers: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_the_demo_books_priya_when_run_on_a_friday():
    # From a Friday, "two weekdays ahead" landed on Monday 14:00, where the sandbox seeds the board call,
    # so the demo's free-time request got alternatives instead of a booking (and test_e2e failed on Fridays).
    c = Config(root=ROOT, runtime=Path(tempfile.mkdtemp(prefix="leash-friday-")), port_offset=950)
    friday = datetime(2026, 12, 4, 10, 0, tzinfo=ZoneInfo(c.timezone))
    c.policy["mail"]["send"]["undo_window_seconds"] = 0
    stack = SandboxStack(c)
    stack.start(today=friday.date())
    try:
        deliver_demo(c, Clock(c.timezone, friday))
        res = Runner(c, trigger="test-friday", clock=Clock(c.timezone, friday), send_digest=False).run_once()
        decisions = {o.subject: o.decision for o in res.outcomes}
        assert decisions["Q1 roadmap sync"] == "book"
        assert decisions["Contract review call"] == "propose_alternatives"
    finally:
        stack.stop()
        shutil.rmtree(c.paths.runtime, ignore_errors=True)


def test_no_confirmation_is_sent_for_a_hold_that_failed():
    # Someone books Priya's slot after Leash read the calendar and before it writes the hold. The executor's
    # re-check refuses the hold, but the confirmation ("I've put a tentative hold") used to go out anyway.
    c = Config(root=ROOT, runtime=Path(tempfile.mkdtemp(prefix="leash-holdfail-")), port_offset=960)
    c.policy["mail"]["send"]["undo_window_seconds"] = 0
    stack = SandboxStack(c)
    stack.start()
    try:
        deliver_demo(c, Clock(c.timezone))

        def someone_books_it(rec: dict) -> None:
            act = rec["data"].get("action", {}) if rec["type"] == "policy.decision" else {}
            if act.get("type") == "calendar.hold":
                a = act["args"]
                stack.calendar.put_event("booked-by-a-colleague", datetime.fromisoformat(a["start"]),
                                         datetime.fromisoformat(a["end"]), "Booked a moment ago", status="CONFIRMED")

        res = Runner(c, trigger="test-hold-fails", send_digest=False, on_event=someone_books_it).run_once()
        priya = next(o for o in res.outcomes if o.subject == "Q1 roadmap sync")
        status = {a["type"]: a["status"] for a in priya.actions}
        assert status["calendar.hold"] == "failed"  # the re-check caught the clash
        assert status["mail.reply"] == "failed"  # ...and the confirmation was stopped
        assert not MailStore(c.paths.mail).all_messages("priya@example.com")
    finally:
        stack.stop()
        shutil.rmtree(c.paths.runtime, ignore_errors=True)


def test_when_the_model_answers_junk_requests_wait_in_needs_you():
    # The real client retries every model, then the reader falls back to "a human should read this one".
    # The rules planner read that as "not a meeting request" and filed real requests in Other.
    from leash.judge import junk_model_server, use_junk_model
    c = Config(root=ROOT, runtime=Path(tempfile.mkdtemp(prefix="leash-junk-")), port_offset=970)
    c.policy["mail"]["send"]["undo_window_seconds"] = 0
    stack = SandboxStack(c)
    stack.start()
    calls: Counter = Counter()
    srv = junk_model_server(calls)
    try:
        use_junk_model(c, srv)
        deliver_demo(c, Clock(c.timezone))
        res = Runner(c, trigger="test-model-junk", provider="groq", send_digest=False).run_once()
        folders = {o.subject: o.folder for o in res.outcomes}
        assert folders["Q1 roadmap sync"] == folders["Contract review call"] == "NeedsYou"
        assert folders["URGENT - need a favour before the board meeting"] == "Suspicious"  # code alone caught it
        mail = MailStore(c.paths.mail)
        assert not any(mail.all_messages(a) for a in ("priya@example.com", "arjun.mehta@example.org"))
        assert len(calls) >= 2  # every model was tried, none was believed
    finally:
        os.environ.pop("LEASH_FAKE_MODEL_KEY", None)
        srv.shutdown()
        srv.server_close()
        stack.stop()
        shutil.rmtree(c.paths.runtime, ignore_errors=True)


def test_a_worker_gets_the_ports_of_the_supervisor_that_starts_it(cfg, monkeypatch):
    # The worker builds its own Config. Without the ports, a supervisor on shifted ports (a judge or test
    # sandbox) started a worker that talked to the default stack's mail and calendar.
    seen: dict = {}

    class Proc:
        pid, stdout = 4242, []

    def popen(cmd, **kw):
        seen.update(kw["env"])
        return Proc()

    monkeypatch.setattr("leash.supervisor.subprocess.Popen", popen)
    Supervisor(cfg, provider="mock", log=lambda _line: None)._start_worker()
    assert seen["LEASH_RUNTIME"] == str(cfg.paths.runtime)
    for name in ("smtp", "caldav", "web", "dashboard"):
        assert seen[f"LEASH_{name.upper()}_PORT"] == str(cfg.port(name))


def test_dashboard_refuses_other_host_names_and_answers_a_refused_decision(cfg):
    dash = Dashboard(cfg)
    dash._sent_mail = lambda: []
    dash._calendar = lambda: []
    dash.start()
    base = f"http://{cfg.host}:{cfg.port('dashboard')}"
    try:
        # DNS rebinding: a page on another host name that resolves to 127.0.0.1 is same-origin to the
        # browser, so it could read /api/state (the token too) unless the server checks the Host header.
        assert _call("GET", base + "/api/state", {"Host": "attacker.example:80"})[0] == 403
        code, state = _call("GET", base + "/api/state")
        assert code == 200 and state["token"]
        token = {"X-Leash-Token": state["token"]}
        assert _call("POST", base + "/api/kill", {**token, "Host": "attacker.example"})[0] == 403
        assert not cfg.paths.kill_file.exists()
        # Approving something that is not waiting: a clear 409 from this dashboard's own runtime. It used to
        # run the CLI with the default config, whose SystemExit dropped the connection without an answer.
        code, body = _call("POST", base + "/api/approve/a-missing", token)
        assert code == 409 and "no action a-missing" in body["error"]
    finally:
        dash.stop()
