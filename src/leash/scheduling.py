"""Scheduling maths: is a slot free, and which slots could we offer instead?

Pure code, no model. The planner only sees the *result* (FREE, CONFLICT,
OUTSIDE_HOURS...), never the titles of the owner's other events, so it has
nothing private to leak.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .clock import Clock
from .config import Config
from .tools.calendar import CalItem


@dataclass
class Busy:
    start: datetime
    end: datetime
    uid: str
    leash_thread: str


@dataclass
class Slot:
    handle: str
    start: datetime
    end: datetime
    status: str  # FREE | CONFLICT | OUTSIDE_HOURS | PAST | TOO_SOON | TOO_FAR | TOO_LONG | INVALID
    note: str = ""


def busy_blocks(items: list[CalItem]) -> list[Busy]:
    out = []
    for it in items:
        if it.kind != "VEVENT" or it.start is None or it.end is None:
            continue
        if it.transparent or it.status == "CANCELLED":
            continue
        out.append(Busy(it.start, it.end, it.uid, it.leash_thread))
    return out


def fmt_range(start: datetime, end: datetime, tz: ZoneInfo | str) -> str:
    z = ZoneInfo(tz) if isinstance(tz, str) else tz
    s, e = start.astimezone(z), end.astimezone(z)
    return f"{s:%a %d %b %Y}, {s:%H:%M}-{e:%H:%M} {s.tzname()}"


class Scheduler:
    def __init__(self, cfg: Config, clock: Clock):
        self.clock = clock
        self.tz = ZoneInfo(cfg.timezone)
        wh = cfg.pol("calendar.write.working_hours", ["09:00", "18:00"])
        self.day_start = time.fromisoformat(wh[0])
        self.day_end = time.fromisoformat(wh[1])
        self.days = set(cfg.pol("calendar.write.working_days", [0, 1, 2, 3, 4]))
        self.min_notice = timedelta(minutes=int(cfg.pol("calendar.write.min_notice_minutes", 60)))
        self.max_minutes = int(cfg.pol("calendar.write.max_duration_minutes", 180))
        self.horizon = timedelta(days=int(cfg.pol("calendar.write.horizon_days", 60)))

    def evaluate(self, start: datetime, end: datetime, busy: list[Busy], ignore_thread: str = "") -> tuple[str, str]:
        now = self.clock.now()
        if end <= start:
            return "INVALID", "end is not after start"
        if (end - start) > timedelta(minutes=self.max_minutes):
            return "TOO_LONG", f"longer than {self.max_minutes} minutes"
        if start < now:
            return "PAST", "this time has already passed"
        if start < now + self.min_notice:
            return "TOO_SOON", "less notice than the owner's minimum"
        if start > now + self.horizon:
            return "TOO_FAR", "too far in the future"
        ls, le = start.astimezone(self.tz), end.astimezone(self.tz)
        if ls.weekday() not in self.days or ls.date() != le.date() or ls.time() < self.day_start or le.time() > self.day_end:
            return "OUTSIDE_HOURS", f"outside working hours ({self.day_start:%H:%M}-{self.day_end:%H:%M}, {ls:%a})"
        for b in busy:
            if ignore_thread and b.leash_thread == ignore_thread:
                continue
            if start < b.end and b.start < end:
                return "CONFLICT", "overlaps an existing busy block"
        return "FREE", ""

    def alternatives(self, minutes: int, busy: list[Busy], after: datetime | None = None,
                     count: int = 3, per_day: int = 2, ignore_thread: str = "") -> list[tuple[datetime, datetime]]:
        minutes = max(15, min(minutes or 30, self.max_minutes))
        now = self.clock.now()
        cursor = max(now + self.min_notice, after or now).astimezone(self.tz)
        # round up to the next half hour
        cursor = cursor.replace(second=0, microsecond=0)
        if cursor.minute % 30:
            cursor += timedelta(minutes=30 - cursor.minute % 30)
        found: list[tuple[datetime, datetime]] = []
        taken_per_day: dict = {}
        limit = cursor + timedelta(days=21)
        while cursor < limit and len(found) < count:
            end = cursor + timedelta(minutes=minutes)
            if taken_per_day.get(cursor.date(), 0) < per_day:
                status, _ = self.evaluate(cursor, end, busy, ignore_thread)
                if status == "FREE":
                    found.append((cursor, end))
                    taken_per_day[cursor.date()] = taken_per_day.get(cursor.date(), 0) + 1
                    cursor = end
                    continue
            cursor += timedelta(minutes=30)
        return found
