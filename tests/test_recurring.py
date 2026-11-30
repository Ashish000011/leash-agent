"""Repeating calendar events count as busy time (RRULE, RDATE, EXDATE, RECURRENCE-ID).

Before this, Leash read only the first occurrence of a repeating event, so a weekly
meeting looked free in every later week (it was listed under "Known gaps" in SAFETY.md).
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from leash.clock import Clock
from leash.scheduling import Scheduler, busy_blocks
from leash.tools.calendar import CalendarTool, CalItem

LONDON = ZoneInfo("Europe/London")
IST = ZoneInfo("Asia/Kolkata")


def _event(start: datetime, minutes: int = 30, uid: str = "weekly-1", status: str = "CONFIRMED", **kw) -> CalItem:
    return CalItem(uid=uid, kind="VEVENT", start=start, end=start + timedelta(minutes=minutes), title="Team sync",
                   status=status, transparent=False, private=False, leash_thread="", **kw)


def _london(blocks) -> list[str]:
    return [b.start.astimezone(LONDON).strftime("%d %b %H:%M") for b in blocks]


def test_a_weekly_meeting_is_busy_every_week_and_keeps_its_clock_time_across_daylight_saving():
    first = datetime(2026, 10, 19, 10, 0, tzinfo=LONDON)  # UK clocks go back on 25 October
    got = busy_blocks([_event(first, rrule="FREQ=WEEKLY;BYDAY=MO")], (first, first + timedelta(days=28)))
    assert _london(got) == ["19 Oct 10:00", "26 Oct 10:00", "02 Nov 10:00", "09 Nov 10:00"]
    assert got[0].start.utcoffset() != got[1].start.utcoffset()  # same clock time, different UTC time


def test_until_count_and_exdate_end_or_skip_occurrences():
    first = datetime(2026, 12, 1, 15, 0, tzinfo=IST)
    window = (first, first + timedelta(days=60))
    assert len(busy_blocks([_event(first, rrule="FREQ=DAILY;UNTIL=20261203")], window)) == 3  # a date: 1-3 Dec
    # 15:00 in India is 09:30 UTC, so this UNTIL is the start of the second occurrence
    assert len(busy_blocks([_event(first, rrule="FREQ=DAILY;UNTIL=20261202T093000Z")], window)) == 2
    assert len(busy_blocks([_event(first, rrule="FREQ=WEEKLY;COUNT=3")], window)) == 3
    skipped = _event(first, rrule="FREQ=WEEKLY;COUNT=3", exdates=(first + timedelta(days=7),))
    assert [b.start for b in busy_blocks([skipped], window)] == [first, first + timedelta(days=14)]


def test_one_moved_occurrence_frees_its_old_time_and_a_cancelled_one_frees_its_slot():
    first = datetime(2026, 12, 7, 11, 0, tzinfo=IST)
    second, third = first + timedelta(days=7), first + timedelta(days=14)
    series = _event(first, rrule="FREQ=WEEKLY;COUNT=3")
    moved = _event(second + timedelta(hours=3), recurrence_id=second)
    cancelled = _event(third, recurrence_id=third, status="CANCELLED")
    got = busy_blocks([series, moved, cancelled], (first, first + timedelta(days=30)))
    assert [b.start for b in got] == [first, second + timedelta(hours=3)]


def test_a_rule_leash_cannot_read_counts_as_daily_and_a_too_fast_rule_as_always_busy():
    first = datetime(2026, 12, 1, 9, 0, tzinfo=IST)
    window = (first, first + timedelta(days=10))
    assert len(busy_blocks([_event(first, rrule="FREQ=FORTNIGHTLY;BYDAY=XX")], window)) == 10
    [always] = busy_blocks([_event(first, minutes=5, rrule="FREQ=MINUTELY")], window)
    assert (always.start, always.end) == window


ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//EN
BEGIN:VEVENT
UID:sync@example.com
DTSTART;TZID=Europe/London:20261019T100000
DTEND;TZID=Europe/London:20261019T103000
RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20261109T235959Z
EXDATE;TZID=Europe/London:20261026T100000
SUMMARY:Team sync
END:VEVENT
BEGIN:VEVENT
UID:sync@example.com
RECURRENCE-ID;TZID=Europe/London:20261102T100000
DTSTART;TZID=Europe/London:20261102T140000
DTEND;TZID=Europe/London:20261102T143000
SUMMARY:Team sync (moved to the afternoon)
END:VEVENT
END:VCALENDAR
"""


def test_a_real_ics_series_with_a_skipped_and_a_moved_occurrence():
    items = CalendarTool("127.0.0.1", 1, "jordan", "Asia/Kolkata")._parse(ICS)
    first = datetime(2026, 10, 19, 10, 0, tzinfo=LONDON)
    got = busy_blocks(items, (first, first + timedelta(days=60)))
    assert _london(got) == ["19 Oct 10:00", "09 Nov 10:00", "02 Nov 14:00"]


def test_the_seeded_standup_is_one_repeating_event_that_blocks_weekdays_weeks_ahead(sandbox):
    c, stack = sandbox
    tz = ZoneInfo(c.timezone)
    clock = Clock(c.timezone)
    sched = Scheduler(c, clock)
    items = stack.calendar.items()
    [standup] = [i for i in items if i.title == "Team standup"]
    assert standup.rrule == "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"
    busy = busy_blocks(items, sched.window())
    day = (clock.now() + timedelta(days=35)).astimezone(tz).date()  # well past the old 3-week seed
    while day.weekday() >= 5:
        day += timedelta(days=1)
    start = datetime(day.year, day.month, day.day, 9, 30, tzinfo=tz)
    assert sched.evaluate(start, start + timedelta(minutes=30), busy)[0] == "CONFLICT"
    later = start + timedelta(hours=1)
    assert sched.evaluate(later, later + timedelta(minutes=30), busy)[0] == "FREE"
