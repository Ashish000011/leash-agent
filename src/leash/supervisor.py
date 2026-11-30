"""Supervisor: the trigger and the outer half of the kill switch.

It watches the owner's sandbox inbox. When new mail lands it starts ONE
worker process (`leash run`) to handle it, so the agent runs unattended from
trigger to result and then exits.

The supervisor sits outside the agent. If the kill switch is engaged and the
worker has not stopped by itself within the grace period, the supervisor
force-terminates it. While the switch is engaged no new run starts; after a
re-arm (from the dashboard or `leash rearm`) it watches the inbox again.

A run that dies mid-message (kill switch, force-stop, crash, watchdog) leaves
that message claimed but not handled. The supervisor hands it back to the
inbox, so the next run handles it, and nothing already done is repeated.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from email import policy as email_policy
from email.parser import BytesHeaderParser
from email.utils import parseaddr
from typing import Callable

from .agent.run import new_run_id
from .audit import AuditLog
from .clock import Clock
from .config import Config
from .killswitch import KillSwitch
from .mailstore import MailStore


class Supervisor:
    MAX_RETURNS = 2  # a message whose run dies a third time goes to NeedsYou instead of being tried again

    def __init__(self, cfg: Config, provider: str | None = None, now: str | None = None,
                 grace: float = 2.0, log: Callable[[str], None] = print):
        self.cfg = cfg
        self.provider = provider
        self.ks = KillSwitch(cfg.paths.kill_file)
        self.mail = MailStore(cfg.paths.mail)
        self.grace = grace
        self.log = log
        self.audit = AuditLog(cfg.paths.runs / "supervisor.jsonl", "supervisor")
        self.proc: subprocess.Popen | None = None
        self.run_id = ""
        self.started = 0.0
        self.max_wall = float(cfg.pol("budget.max_wall_seconds", 900)) + 60
        self._stop = threading.Event()
        self._sim_start = datetime.fromisoformat(now.replace("Z", "+00:00")) if now else None
        self._real_start = time.time()
        self.state_file = cfg.paths.runtime / "supervisor.json"
        self._starts: list[float] = []
        self._paused_until = 0.0
        self._write_state()

    def _has_inbound_mail(self) -> bool:
        """New mail from the outside world. Leash's own digests and notes never trigger a run."""
        if not self.mail.list_new(self.cfg.owner_email):
            return False
        from .store import Store
        from .tools.mail import MailTool
        if not self.cfg.paths.db.exists():
            return True
        inbound, _ = MailTool(self.cfg, self.mail).inbound_new(Store(self.cfg.paths.db).is_own)
        return bool(inbound)

    def _loop_guard(self) -> bool:
        """Circuit breaker on the trigger itself: too many runs too fast means something is wrong."""
        now = time.monotonic()
        if now < self._paused_until:
            return False
        self._starts = [t for t in self._starts if now - t < 120]
        if len(self._starts) >= 6:
            self._paused_until = now + 300
            self.audit.write("trigger.loop_guard", runs_last_2_min=len(self._starts), paused_s=300,
                             note="more than 6 runs in 2 minutes: not starting more for 5 minutes")
            self.log("[supervisor] LOOP GUARD: 6 runs in 2 minutes; pausing the trigger for 5 minutes")
            return False
        return True

    def _write_state(self) -> None:
        state = {"pid": os.getpid(), "worker_pid": self.proc.pid if self.proc else None, "run_id": self.run_id,
                 "running": self.proc is not None, "updated": time.time()}
        try:
            self.state_file.write_text(json.dumps(state), encoding="utf-8")
        except OSError:
            pass

    def _now_arg(self) -> list[str]:
        if not self._sim_start:
            return []
        sim = self._sim_start + timedelta(seconds=time.time() - self._real_start)
        return ["--now", sim.isoformat()]

    def _start_worker(self) -> None:
        self.run_id = new_run_id(Clock(self.cfg.timezone))
        cmd = [sys.executable, "-m", "leash", "run", "--trigger", "new-mail", "--run-id", self.run_id, *self._now_arg()]
        if self.provider:
            cmd += ["--provider", self.provider]
        # The worker builds its own Config, so hand it this one's folders and ports: a judge or test
        # sandbox runs on shifted ports, and its worker must never reach another stack's mail or calendar.
        # LEASH_INBOX: the worker reads the same inbox as this supervisor (real-inbox mode or the sandbox),
        # set explicitly so a stray value in the environment can never switch a sandbox run to a real mailbox.
        env = {**os.environ, "LEASH_HOME": str(self.cfg.paths.root), "LEASH_RUNTIME": str(self.cfg.paths.runtime),
               "PYTHONUNBUFFERED": "1", "LEASH_INBOX": "real" if self.cfg.real else "sandbox",
               **{f"LEASH_{n.upper()}_PORT": str(self.cfg.port(n)) for n in ("smtp", "caldav", "web", "dashboard")}}
        kw: dict = {}
        if os.name == "nt":  # Ctrl+C in this console must not reach the worker; the kill switch does that
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        self.proc = subprocess.Popen(cmd, cwd=str(self.cfg.paths.root), env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
                                     encoding="utf-8", errors="replace", **kw)
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
        self.started = time.monotonic()
        self.audit.write("worker.start", run=self.run_id, pid=self.proc.pid, trigger="new mail in the inbox")
        self.log(f"[supervisor] new mail -> started run {self.run_id} (pid {self.proc.pid})")
        self._write_state()

    def _pump(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:  # relay the worker's progress lines
            self.log("  " + line.rstrip())

    def _return_unfinished(self, run_id: str = "", code: int | None = None) -> None:
        """Hand mail a dead run left half-done back to the inbox.

        A run claims a message (new/ -> cur/) before working on it and files it when done, so a message
        still in cur/ with no `messages` row belongs to a run that stopped in the middle. Retrying it is
        safe: every action has an idempotency key per message or thread, so a hold already made is reused
        and a reply the kill switch cancelled can never be sent. After MAX_RETURNS it goes to NeedsYou."""
        from .store import Store
        if not self.cfg.paths.db.exists():
            return
        store = Store(self.cfg.paths.db)
        if run_id and store.run_close_if_open(run_id, "killed" if self.ks.engaged_now() else "failed",
                                              f"the worker exited (code {code}) before closing its run"):
            self.audit.write("run.closed_by_supervisor", run=run_id, code=code)
        since = (datetime.now(timezone.utc) - timedelta(seconds=self.max_wall)).isoformat(timespec="milliseconds")
        if store.open_runs(since):
            return  # another run is still working (a `leash run` by hand); its mail is not ours to move
        owner = self.cfg.owner_email
        for key in self.mail.claimed(owner):
            if store.message_known(key):
                continue  # handled; it is only waiting to be filed
            n = store.note_returned(key, run_id or "unknown")
            if n > self.MAX_RETURNS:
                headers = BytesHeaderParser(policy=email_policy.compat32).parsebytes(self.mail.read(owner, key) or b"")
                self.mail.file(owner, key, "NeedsYou")
                store.message_upsert(key, run_id=run_id, subject=str(headers.get("Subject", ""))[:200],
                                     sender=parseaddr(str(headers.get("From", "")))[1], status="gave_up",
                                     decision="needs_you", folder="NeedsYou",
                                     summary=f"Leash stopped {n - 1} times while handling this message; not retried.")
                self.audit.write("item.gave_up", key=key, run=run_id, returns=n - 1, folder="NeedsYou")
                self.log(f"[supervisor] {key}: interrupted {n - 1} times; filed in NeedsYou for the owner")
            elif self.mail.unclaim(owner, key):
                self.audit.write("item.returned", key=key, run=run_id, attempt=n,
                                 note="its run stopped mid-message; back in the inbox for the next run")
                self.log(f"[supervisor] run {run_id or '(earlier)'} stopped mid-message: {key} is back in the inbox")

    def _return_unfinished_safely(self, run_id: str = "", code: int | None = None) -> None:
        try:
            self._return_unfinished(run_id, code)
        except Exception as e:  # never let clean-up stop the watcher; the mail stays where it is
            self.audit.write("supervisor.error", where="return unfinished mail", error=f"{type(e).__name__}: {e}")
            self.log(f"[supervisor] could not return unfinished mail: {e}")

    def loop(self) -> None:
        kill_seen: float | None = None
        self._return_unfinished_safely()  # mail a previous session left half-done (crash, power cut)
        while not self._stop.is_set():
            try:
                if self.proc is not None:
                    code = self.proc.poll()
                    if code is not None:
                        self.audit.write("worker.exit", run=self.run_id, code=code)
                        self.log(f"[supervisor] run {self.run_id} finished (exit {code}); watching the inbox again")
                        self.proc, kill_seen = None, None
                        self._return_unfinished_safely(self.run_id, code)
                        self._write_state()
                    elif self.ks.engaged():
                        kill_seen = kill_seen or time.monotonic()
                        if time.monotonic() - kill_seen > self.grace:
                            self.proc.kill()
                            self.audit.write("kill.escalated", run=self.run_id, pid=self.proc.pid, grace_s=self.grace,
                                             note="worker was still alive after the grace period; force-terminated")
                            self.log(f"[supervisor] worker did not stop within {self.grace}s: force-terminated")
                    elif time.monotonic() - self.started > self.max_wall:
                        self.proc.kill()
                        self.audit.write("watchdog.timeout", run=self.run_id, limit_s=self.max_wall)
                        self.log("[supervisor] watchdog: run exceeded its time limit and was terminated")
                # No worker: engaged_now() reads the KILL file, so a re-arm made elsewhere counts.
                # (While a worker runs, engaged() above stays latched: a killed run is always stopped.)
                elif not self.ks.engaged_now() and self._has_inbound_mail() and self._loop_guard():
                    self._stop.wait(1.5)  # let a burst of mail land so one run handles all of it
                    self._starts.append(time.monotonic())
                    self._start_worker()
                self._stop.wait(0.1)
            except KeyboardInterrupt:
                if self.proc is not None and not self.ks.engaged():
                    self.ks.engage("ctrl-c", "Ctrl+C in the supervisor console")
                    self.log("[supervisor] Ctrl+C: KILL SWITCH ENGAGED. Press Ctrl+C again to shut down.")
                    continue
                raise

    def stop(self) -> None:
        self._stop.set()
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
        self.proc = None
        self._write_state()
