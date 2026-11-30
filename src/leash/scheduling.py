"""Scheduling maths: is a slot free, and which slots could we offer instead?

Pure code, no model. The planner only sees the *result* (FREE, CONFLICT,
OUTSIDE_HOURS...), never the titles of the owner's other events, so it has
nothing private to leak.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

from .clock import Clock
from .config import Config
from .tools.calendar import CalItem

# A rule that repeats every second or minute means "busy all the time"; expanding it would never end.
_TOO_FAST = ("SECONDLY", "MINUTELY")
# More occurrences than this inside the scheduler's window also means "busy all the time".
_MAX_OCCURRENCES = 2000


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


def _split_until(rule: str, tz) -> tuple[str, datetime | None]:
    """Take UNTIL out of an RRULE and return it as a time-zone-aware datetime.

    Calendars write UNTIL three ways (a date, a UTC time, a local time), and dateutil
    refuses two of them when DTSTART has a time zone, so Leash applies UNTIL itself."""
    keep, until = [], None
    for part in rule.split(";"):
        key, _, value = part.partition("=")
        if key.strip().upper() != "UNTIL":
            keep.append(part)
            continue
        v = value.strip().upper()
        if v.endswith("Z"):
            until = datetime.strptime(v, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        elif "T" in v:
            until = datetime.strptime(v, "%Y%m%dT%H%M%S").replace(tzinfo=tz)
        else:  # a date: occurrences on that day still count
            until = datetime.strptime(v, "%Y%m%d").replace(tzinfo=tz) + timedelta(days=1, seconds=-1)
    return ";".join(keep), until


def occurrences(it: CalItem, window: tuple[datetime, datetime]) -> list[tuple[datetime, datetime]]:
    """Every (start, end) of a repeating event that overlaps the window.

    As in RFC 5545: DTSTART is the first occurrence, RRULE and RDATE add more, and EXDATE
    removes some. The clock time is kept across daylight-saving changes (a 10:00 London
    meeting stays at 10:00). If a rule cannot be read, Leash assumes the worst: the event
    happens every day at that time. Busy time that is too much is safer than a double booking."""
    lo, hi = window
    length = it.end - it.start
    starts = {it.start, *it.rdates}
    for text in it.rrule.splitlines():
        try:
            rule, until = _split_until(text, it.start.tzinfo)
            freq = re.search(r"FREQ=([A-Z]+)", rule.upper())
            if freq and freq.group(1) in _TOO_FAST:
                return [(max(lo, it.start), hi)] if it.start < hi else []
            found = rrulestr(rule, dtstart=it.start).between(lo - length, hi, inc=True)
            starts.update(s for s in found if until is None or s <= until)
        except Exception:  # any rule we cannot read: assume it repeats daily (see the docstring)
            starts.update(rrulestr("FREQ=DAILY", dtstart=it.start).between(lo - length, hi, inc=True))
    excluded = set(it.exdates)
    out = sorted((s, s + length) for s in starts if s not in excluded and s < hi and s + length > lo)
    if len(out) > _MAX_OCCURRENCES:
        return [(out[0][0], hi)]
    return out


def busy_blocks(items: list[CalItem], window: tuple[datetime, datetime] | None = None) -> list[Busy]:
    """Busy time from calendar items.

    Repeating events are expanded inside `window`, the span the scheduler can book in
    (`Scheduler.window`). A single occurrence that was moved or cancelled is stored as a
    separate item with a RECURRENCE-ID; it replaces the occurrence the rule would have made."""
    replaced = {(it.uid, it.recurrence_id) for it in items if it.recurrence_id is not None}
    out = []
    for it in items:
        if it.kind != "VEVENT" or it.start is None or it.end is None:
            continue
        if it.transparent or it.status == "CANCELLED":
            continue
        if it.recurrence_id is None and (it.rrule or it.rdates):
            span = window or (it.start, it.start + timedelta(days=366))
            out += [Busy(s, e, it.uid, it.leash_thread) for s, e in occurrences(it, span)
                    if (it.uid, s) not in replaced]
        else:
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

    def window(self) -> tuple[datetime, datetime]:
        """Every slot the scheduler could ever accept lies inside this span, so repeating
        events only need expanding this far (`busy_blocks`)."""
        now = self.clock.now()
        return now - timedelta(days=1), now + self.horizon + timedelta(days=1)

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
