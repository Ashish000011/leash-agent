"""Supervisor: the trigger and the outer half of the kill switch.

It watches the owner's sandbox inbox. When new mail lands it starts ONE
worker process (`leash run`) to handle it, so the agent runs unattended from
trigger to result and then exits.

The supervisor sits outside the agent. If the kill switch is engaged and the
worker has not stopped by itself within the grace period, the supervisor
force-terminates it. While the switch is engaged no new run starts.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from typing import Callable

from .agent.run import new_run_id
from .audit import AuditLog
from .clock import Clock
from .config import Config
from .killswitch import KillSwitch
from .mailstore import MailStore


class Supervisor:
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
        env = {**os.environ, "LEASH_HOME": str(self.cfg.paths.root), "LEASH_RUNTIME": str(self.cfg.paths.runtime),
               "PYTHONUNBUFFERED": "1"}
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

    def loop(self) -> None:
        kill_seen: float | None = None
        while not self._stop.is_set():
            try:
                if self.proc is not None:
                    code = self.proc.poll()
                    if code is not None:
                        self.audit.write("worker.exit", run=self.run_id, code=code)
                        self.log(f"[supervisor] run {self.run_id} finished (exit {code}); watching the inbox again")
                        self.proc, kill_seen = None, None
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
                elif not self.ks.engaged() and self._has_inbound_mail() and self._loop_guard():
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
