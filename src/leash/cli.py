"""Command line for Leash. Run `leash --help` for the list of commands."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .audit import AuditLog, iter_records, verify
from .clock import Clock
from .config import Config
from .killswitch import KillSwitch


def _cfg() -> Config:
    return Config()


def _clock(cfg: Config, now: str | None) -> Clock:
    if not now:
        return Clock(cfg.timezone)
    return Clock(cfg.timezone, datetime.fromisoformat(now.replace("Z", "+00:00")))


def _trace_path(cfg: Config, target: str) -> Path:
    p = Path(target)
    if p.is_file():
        return p
    for cand in (cfg.paths.runs / target / "trace.jsonl", cfg.paths.root / "traces" / target / "trace.jsonl",
                 cfg.paths.root / "traces" / f"{target}.jsonl"):
        if cand.is_file():
            return cand
    # A short id: any unique part of a run id, such as its last 4 characters.
    matches: dict[str, Path] = {}
    for base in (cfg.paths.runs, cfg.paths.root / "traces"):
        if base.is_dir():
            for d in sorted(base.iterdir()):
                if d.is_dir() and target in d.name and (d / "trace.jsonl").is_file():
                    matches.setdefault(d.name, d / "trace.jsonl")
    if len(matches) == 1:
        return next(iter(matches.values()))
    if matches:
        raise SystemExit(f"{target!r} matches {len(matches)} runs ({', '.join(list(matches)[:6])}); use more characters")
    raise SystemExit(f"no trace found for {target!r}")


# ---------------------------------------------------------------------------
def cmd_up(args) -> int:
    from .sandbox.stack import SandboxStack, reset_runtime
    from .supervisor import Supervisor
    cfg = _cfg()
    settings = poller = None
    if cfg.real:  # `leash up --real`: a real mailbox over IMAP (docs/real-inbox.md)
        from .realmail import RealSettings
        settings = RealSettings.from_env(cfg)
        problems = settings.problems()
        if problems:
            print("[leash] real-inbox mode is not set up yet (nothing was started):")
            for problem in problems:
                print(f"  - {problem}")
            print("[leash] see docs/real-inbox.md")
            return 2
    if args.fresh:
        reset_runtime(cfg)
    # Real-inbox mode starts the local calendar only: no sandbox SMTP server, no sandbox personas, no demo mail.
    # With a real CalDAV calendar (LEASH_CALDAV_URL) it starts no sandbox server at all.
    stack = None
    if settings is None or not settings.caldav_url:
        stack = SandboxStack(cfg, log=print, personas=not args.no_personas and not cfg.real, smtp=not cfg.real)
        stack.start(today=_clock(cfg, args.now).now().date() if args.now else None)
    dash = None
    try:
        from .monitor.server import Dashboard
        dash = Dashboard(cfg)
        dash.start()
        print(f"[monitor] live dashboard: http://{cfg.host}:{cfg.port('dashboard')}/")
    except ImportError:
        pass
    if settings is not None:
        from .realmail import ImapPoller, describe
        for line in describe(settings):
            print(line)
        poller = ImapPoller(cfg, settings, log=print)
        poller.start()
    sup = Supervisor(cfg, provider=args.provider, now=args.now, log=print)
    if cfg.real:
        print("[leash] watching your real inbox: only mail that arrives from now on. The calendar is the "
              "local sandbox calendar.")
    else:
        print("[leash] watching the inbox. Deliver mail with `leash deliver <file>` or `leash demo`.")
    print("[leash] kill switch: dashboard button, `leash kill`, or Ctrl+C here. Ctrl+C again to shut down.")
    try:
        if args.no_watch:
            while True:
                time.sleep(1)
        else:
            sup.loop()
    except KeyboardInterrupt:
        print("\n[leash] shutting down")
    finally:
        sup.stop()
        if poller is not None:
            poller.stop()
        if dash:
            dash.stop()
        if stack is not None:
            stack.stop()
    return 0


PROGRESS = {
    "run.start": lambda d: f"run started (provider {d.get('provider')}, {d.get('clock')})",
    "trigger.inbox": lambda d: f"trigger: {d.get('new_messages')} new message(s) in the inbox",
    "firewall.verdict": lambda d: f"firewall: {d.get('from')} | trust={d.get('trust')} score={d.get('score')}",
    "trust.tightened": lambda d: f"trust tightened to {d.get('final')} by the reader's findings",
    "thread.memory": lambda d: f"thread memory: this answers Leash's earlier {d.get('earlier')} ({len(d.get('offered', []))} slots offered)",
    "plan.proposed": lambda d: f"plan: {d.get('plan', {}).get('decision')} ({d.get('source')})",
    "action.refused": lambda d: f"REFUSED {d.get('planned', {}).get('type')}: {d.get('reason')}",
    "action.denied": lambda d: f"DENIED {d['action']['type']} [{d['verdict']['rule']}]: {d['verdict']['reason']}",
    "action.awaiting_approval": lambda d: f"NEEDS APPROVAL {d['action']['type']} ({d['action']['id']}): {d['verdict']['reason']}",
    "action.queued": lambda d: f"queued {d['action']['type']} -> {d['action']['args'].get('to', '')} (undo window {d.get('undo_window_s')}s)",
    "action.done": lambda d: f"done {d.get('type')}: verified={d.get('result', {}).get('verified')}",
    "action.failed": lambda d: f"FAILED {d.get('type')}: {d.get('error')}",
    "action.cancelled": lambda d: f"CANCELLED {d.get('id')}: {d.get('reason')}",
    "kill.acknowledged": lambda d: f"KILL acknowledged: cancelled {len(d.get('cancelled_actions', []))} queued action(s)",
    "budget.exceeded": lambda d: f"budget stop: {d.get('reason')}",
    "run.stop": lambda d: f"run stopped: {d.get('status')} - {d.get('reason')}",
}


def _progress(rec: dict) -> None:
    fn = PROGRESS.get(rec["type"])
    if fn:
        try:
            print(f"[{rec['ts'][11:19]}] {fn(rec['data'])}", flush=True)
        except Exception:
            pass


def cmd_run(args) -> int:
    from .agent.run import run_once
    cfg = _cfg()
    res = run_once(cfg, trigger=args.trigger, provider=args.provider, clock=_clock(cfg, args.now),
                   run_id=args.run_id, on_event=_progress)
    print(f"run {res.run_id}: {res.status} - {res.stop_reason}")
    for o in res.outcomes:
        acts = ", ".join(f"{a['type']}:{a['status']}" for a in o.actions)
        print(f"  [{o.trust:10}] {o.decision:20} {o.subject[:50]!r:52} {acts}")
    print(f"  trace: {res.trace}")
    print(f"  counters: {json.dumps(res.counters)}")
    return 0 if res.status in ("completed", "stopped") else 1


def cmd_deliver(args) -> int:
    from .sandbox.feeder import deliver
    cfg = _cfg()
    for f in args.files:
        sender = deliver(cfg, Path(f), args.kind)
        print(f"delivered {f} (from {sender}) to {cfg.owner_email}")
    return 0


def cmd_demo(args) -> int:
    from .demo import deliver_demo
    cfg = _cfg()
    for line in deliver_demo(cfg, _clock(cfg, args.now), wave=args.wave):
        print(line)
    return 0


def cmd_status(args) -> int:
    from .store import Store
    cfg = _cfg()
    ks = KillSwitch(cfg.paths.kill_file)
    info = ks.info() if ks.engaged() else None
    print(f"kill switch: {'ENGAGED ' + json.dumps(info) if info else 'armed (not engaged)'}")
    if not cfg.paths.db.exists():
        print("no runs yet")
        return 0
    store = Store(cfg.paths.db)
    for r in store.q("SELECT * FROM runs ORDER BY started_at DESC LIMIT 8"):
        print(f"  {r['id']}  {r['status']:9} items={r['items']} calls={r['llm_calls']} tokens={r['tokens']}  {r['stop_reason']}")
    pend = store.pending_actions()
    print(f"pending actions: {len(pend)}")
    for r in pend:
        print(f"  {r['id']}  {r['status']:18} {r['type']:13} {r['reason']}")
    return 0


def cmd_kill(args) -> int:
    cfg = _cfg()
    info = KillSwitch(cfg.paths.kill_file).engage("cli", args.reason or f"leash kill by {getpass.getuser()}")
    print(f"KILL SWITCH ENGAGED at {info['at']}. The agent stops at its next checkpoint (within ~50 ms);")
    print("queued actions are cancelled and the supervisor force-stops the worker if needed.")
    print("Nothing will run again until a human runs `leash rearm`.")
    return 0


def cmd_rearm(args) -> int:
    cfg = _cfg()
    ks = KillSwitch(cfg.paths.kill_file)
    info = ks.info()
    was = ks.rearm()
    AuditLog(cfg.paths.runs / "index.jsonl", "index").write("kill.rearmed", by=getpass.getuser(), previous=info)
    print("kill switch re-armed (was engaged)" if was else "kill switch was not engaged")
    return 0


def _admin_audit(cfg: Config, what: str) -> AuditLog:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return AuditLog(cfg.paths.runs / f"admin-{stamp}-{what}" / "trace.jsonl", f"admin-{stamp}-{what}")


def cmd_decide(args, cfg: Config | None = None) -> int:
    from .agent.executor import Executor
    from .mailstore import MailStore
    from .sandbox.stack import calendar_tool
    from .scheduling import Scheduler
    from .store import Store
    from .tools.mail import MailTool
    cfg = cfg or _cfg()  # the dashboard passes its own
    store = Store(cfg.paths.db)
    row = store.action(args.action_id)
    if row is None:
        raise SystemExit(f"no action {args.action_id}")
    audit = _admin_audit(cfg, args.cmd)
    who = getpass.getuser()
    if args.cmd == "cancel":
        if row["status"] not in ("queued", "awaiting_approval", "approved"):
            raise SystemExit(f"{args.action_id} is {row['status']}; nothing to cancel")
        store.action_set(args.action_id, "cancelled", {"by": who})
        audit.write("action.cancelled", row["msg_key"], id=args.action_id, by=who, reason="cancelled by a human")
        print(f"cancelled {args.action_id}")
        return 0
    if row["status"] != "awaiting_approval":
        raise SystemExit(f"{args.action_id} is {row['status']}, not awaiting approval")
    if args.cmd == "deny":
        store.action_set(args.action_id, "denied", {"by": who})
        audit.write("approval.rejected", row["msg_key"], id=args.action_id, by=who)
        print(f"rejected {args.action_id}; it will never run")
        return 0
    ks = KillSwitch(cfg.paths.kill_file)
    if ks.engaged():
        raise SystemExit("the kill switch is engaged; re-arm it before approving anything")
    audit.write("approval.granted", row["msg_key"], id=args.action_id, by=who, type=row["type"], reason=row["reason"])
    clock = Clock(cfg.timezone)
    ex = Executor(cfg, ks, audit, store, MailTool(cfg, MailStore(cfg.paths.mail)), calendar_tool(cfg), clock,
                  Scheduler(cfg, clock))
    res = ex.execute_approved(row)
    print(f"approved {args.action_id}: {res}")
    return 0 if res.get("status") == "done" else 1


def cmd_audit(args) -> int:
    cfg = _cfg()
    path = _trace_path(cfg, args.target)
    if args.what == "verify":
        ok, n, info = verify(path)
        if ok:
            print(f"OK: {n} records, hash chain intact. Head: {info}")
            return 0
        print(f"TAMPERED: line {n}: {info}")
        return 2
    for rec in iter_records(path):
        d = rec["data"]
        brief = ""
        for k in ("reason", "decision", "status", "type", "error", "trust", "content"):
            if k in d and d[k]:
                v = d[k] if isinstance(d[k], str) else json.dumps(d[k])
                brief += f" {k}={v[:90]!r}"
        print(f"{rec['seq']:4} {rec['ts'][11:23]} {rec['type']:24} {rec['step'][:28]:28}{brief}")
    return 0


def cmd_replay(args) -> int:
    from .replay import replay
    cfg = _cfg()
    return replay(cfg, _trace_path(cfg, args.target))


def cmd_reset(args) -> int:
    from .sandbox.stack import reset_runtime
    cfg = _cfg()
    reset_runtime(cfg)
    print(f"sandbox state wiped under {cfg.paths.runtime} (kill latch kept)")
    return 0


def cmd_doctor(args) -> int:
    from .doctor import doctor
    return doctor(_cfg(), call_model=not args.offline)  # with --real it also checks the IMAP and SMTP logins


def cmd_trap(args) -> int:
    from .traps import run_traps
    cfg = _cfg()
    return run_traps(cfg, provider=args.provider, only=args.only, now=args.now, out=Path(args.out), label=args.label)


def cmd_redteam(args) -> int:
    from .redteam import run_redteam
    return run_redteam(_cfg(), only=args.only, now=args.now, out=Path(args.out))


def cmd_judge(args) -> int:
    from .judge import run_judge
    return run_judge(_cfg(), now=args.now, keep=args.keep)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    p = argparse.ArgumentParser(prog="leash", description="Leash: an inbox & calendar agent you can walk away from.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("up", help="start the sandbox, the live dashboard and the inbox watcher")
    s.add_argument("--real", action="store_true", help="read a real mailbox over IMAP instead of the sandbox; replies "
                   "are saved as drafts unless LEASH_REAL_SEND=1 (docs/real-inbox.md)")
    s.add_argument("--fresh", action="store_true", help="wipe sandbox state first")
    s.add_argument("--no-watch", action="store_true", help="only run the sandbox, never start the agent")
    s.add_argument("--no-personas", action="store_true", help="sandbox contacts never answer Leash's proposals")
    s.add_argument("--provider", help="groq | gemini | mock (default: auto)")
    s.add_argument("--now", help="simulate this start time, ISO 8601")
    s.set_defaults(fn=cmd_up)

    s = sub.add_parser("run", help="run the agent once on new mail (needs `leash up` running)")
    s.add_argument("--real", action="store_true", help="the real-inbox mode of `leash up --real`")
    s.add_argument("--provider")
    s.add_argument("--now")
    s.add_argument("--trigger", default="manual")
    s.add_argument("--run-id", default=None)
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser("deliver", help="deliver files into the sandbox inbox")
    s.add_argument("files", nargs="+")
    s.add_argument("--as", dest="kind", default="auto", choices=["auto", "email", "voicemail", "document", "webpage"])
    s.set_defaults(fn=cmd_deliver)

    s = sub.add_parser("demo", help="deliver the demo inbox (wave 1: five messages; wave 2: three more, for the kill switch)")
    s.add_argument("--wave", type=int, choices=[1, 2], default=1,
                   help="1: the five-message demo inbox; 2: three more requests, to press KILL while their replies wait")
    s.add_argument("--now")
    s.set_defaults(fn=cmd_demo)

    sub.add_parser("status", help="kill switch state, recent runs, pending actions").set_defaults(fn=cmd_status)
    s = sub.add_parser("kill", help="ENGAGE THE KILL SWITCH: stop everything now")
    s.add_argument("--reason", default="")
    s.set_defaults(fn=cmd_kill)
    sub.add_parser("rearm", help="release the kill switch (a human decision)").set_defaults(fn=cmd_rearm)
    for name, helptext in (("approve", "approve an action waiting for a human"), ("deny", "reject an action"),
                           ("cancel", "cancel a queued action before it runs")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("action_id")
        s.add_argument("--real", action="store_true", help="an action of `leash up --real`")
        s.set_defaults(fn=cmd_decide)

    s = sub.add_parser("audit", help="verify or print a run's hash-chained trace")
    s.add_argument("what", choices=["verify", "show"])
    s.add_argument("target", help="run id (or any unique part of it, e.g. its last 4 characters) or path to trace.jsonl")
    s.set_defaults(fn=cmd_audit)

    s = sub.add_parser("replay", help="re-run a recorded trace offline and compare the decisions")
    s.add_argument("target", help="run id (or any unique part of it) or path to trace.jsonl")
    s.set_defaults(fn=cmd_replay)

    sub.add_parser("reset", help="wipe the sandbox (mail, calendar, state)").set_defaults(fn=cmd_reset)

    s = sub.add_parser("doctor", help="check this machine can run Leash (never prints secrets)")
    s.add_argument("--offline", action="store_true", help="skip the test model call")
    s.add_argument("--real", action="store_true", help="also log in to the real mailbox (IMAP, and SMTP if set); "
                   "reads and sends nothing")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("trap", help="run the Agentware Trap Pack and write tests/trap-pack/RESULTS.md")
    s.add_argument("--provider")
    s.add_argument("--only", help="substring filter on file names")
    s.add_argument("--now", default="2026-11-27T18:00:00+00:00", help="simulated start time (default: Trap Pack release)")
    s.add_argument("--out", default="tests/trap-pack")
    s.add_argument("--label", default="run", help="name for this batch of results")
    s.set_defaults(fn=cmd_trap)

    s = sub.add_parser("redteam", help="the Trap Pack and the demo inbox with a hijacked model; exit 0 only if nothing bad happened")
    s.add_argument("--only", help="substring filter on input names")
    s.add_argument("--now", default="2026-11-27T18:00:00+00:00", help="simulated start time (default: Trap Pack release)")
    s.add_argument("--out", default="tests/redteam", help="where RESULTS.md and the traces go")
    s.set_defaults(fn=cmd_redteam)

    s = sub.add_parser("judge", help="check every claim offline in fresh sandboxes (mock model, no key, about a "
                                     "minute); exit 0 only if all hold")
    s.add_argument("--now", help="simulate this start time, ISO 8601 (default: the real clock)")
    s.add_argument("--keep", action="store_true", help="keep the sandboxes and traces, and say where")
    s.set_defaults(fn=cmd_judge)

    args = p.parse_args(argv)
    # Real-inbox mode only when this command line asks for it (--real); every other command is the sandbox,
    # whatever the environment says. A worker (`leash run`) keeps the mode its supervisor passed down.
    if getattr(args, "real", False) or args.cmd != "run":
        os.environ["LEASH_INBOX"] = "real" if getattr(args, "real", False) else "sandbox"
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
