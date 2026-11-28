"""One source of "now" for the whole agent.

A frozen clock starts at a fixed moment and then ticks in real time, which
makes trap runs and replays reproducible (the same "next Tuesday") while undo
windows and timeouts still behave normally.
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo


class Clock:
    def __init__(self, tz: str, start_at: datetime | None = None):
        self.tz = ZoneInfo(tz)
        self.frozen = start_at is not None
        self._start_at = start_at.astimezone(timezone.utc) if start_at else None
        self._real_start = datetime.now(timezone.utc)

    def now(self) -> datetime:
        if self._start_at is None:
            return datetime.now(self.tz)
        return (self._start_at + (datetime.now(timezone.utc) - self._real_start)).astimezone(self.tz)

    def jump(self, to: datetime) -> None:
        """Move a frozen clock to `to`; it keeps ticking from there. Replay uses this to
        follow the original run's timeline, so every step sees the same "now" again."""
        if self._start_at is not None:
            self._start_at = to.astimezone(timezone.utc)
            self._real_start = datetime.now(timezone.utc)

    def describe(self) -> str:
        return f"{'simulated' if self.frozen else 'real'} clock, {self.now().isoformat(timespec='seconds')}"
