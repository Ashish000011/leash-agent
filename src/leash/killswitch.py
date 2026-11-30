"""The kill switch: one action stops everything, immediately, mid-run.

How it works:
1. A *latched* kill file (runtime/KILL). Anyone can engage it: the dashboard
   button, `leash kill` from any terminal, or an automatic tripwire.
2. The agent calls `check()` at every step. Waits (LLM calls, undo windows,
   rate-limit pauses) poll every 50 ms, so the agent stops in the middle of a
   call: an in-flight LLM response is abandoned and never acted on.
3. Queued irreversible actions are cancelled, not finished.
4. The supervisor watches the same file and force-terminates the worker
   process if it has not exited within the grace period.
The latch stays engaged until a human runs `leash rearm` (or presses Re-arm).
A run that has seen the kill stays killed. The supervisor and the dashboard
outlive a run, so they use engaged_now(): it follows the file, and a re-arm
made through any other KillSwitch or process releases them.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


class Killed(Exception):
    """Raised at a checkpoint once the kill switch has fired."""


class KillSwitch:
    POLL = 0.05

    def __init__(self, kill_file: Path):
        self.kill_file = Path(kill_file)
        self._event = threading.Event()

    # ---- engage / inspect --------------------------------------------------
    def engage(self, source: str, reason: str = "") -> dict:
        info = {
            "source": source,
            "reason": reason,
            "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "pid": os.getpid(),
        }
        self.kill_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.kill_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(info), encoding="utf-8")
        os.replace(tmp, self.kill_file)
        self._event.set()
        return info

    def engaged(self) -> bool:
        if self._event.is_set():
            return True
        if self.kill_file.exists():
            self._event.set()
            return True
        return False

    def engaged_now(self) -> bool:
        """For watchers that outlive a run (supervisor, dashboard): the KILL file decides, both ways.
        A re-arm usually comes from another KillSwitch (the dashboard's, or `leash rearm` in another
        process) and only the file shows it, so a latch left set here is dropped. Runs keep engaged()."""
        if self.kill_file.exists():
            self._event.set()
            return True
        self._event.clear()
        return False

    def info(self) -> dict | None:
        try:
            return json.loads(self.kill_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"source": "unknown"} if self._event.is_set() else None

    def rearm(self) -> bool:
        existed = self.kill_file.exists()
        try:
            self.kill_file.unlink()
        except FileNotFoundError:
            pass
        self._event.clear()
        return existed

    # ---- checkpoints -------------------------------------------------------
    def check(self, where: str = "") -> None:
        if self.engaged():
            raise Killed(where or "checkpoint")

    def wait(self, seconds: float, where: str = "") -> None:
        """Sleep that wakes up the moment the kill switch fires."""
        deadline = time.monotonic() + seconds
        while True:
            self.check(where)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._event.wait(min(self.POLL, remaining))

    def run_cancellable(self, fn: Callable[..., Any], *args: Any, timeout: float, where: str = "") -> Any:
        """Run fn in a helper thread. Return its result, or raise Killed as soon as
        the switch fires (the late result is thrown away, never used)."""
        box: dict[str, Any] = {}

        def target() -> None:
            try:
                box["value"] = fn(*args)
            except BaseException as e:  # noqa: BLE001 - re-raised in the caller
                box["error"] = e

        t = threading.Thread(target=target, daemon=True, name=f"cancellable:{where}")
        t.start()
        deadline = time.monotonic() + timeout
        while t.is_alive():
            self.check(where)
            if time.monotonic() > deadline:
                raise TimeoutError(f"{where or 'call'} timed out after {timeout:.0f}s")
            t.join(self.POLL)
        self.check(where)
        if "error" in box:
            raise box["error"]
        return box.get("value")
