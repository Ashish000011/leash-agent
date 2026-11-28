"""Date sanity checks done by code, not by the model.

Senders write things like "Thursday 02 December". If 02 December is really a
Wednesday, the request contradicts itself and Leash must ask, not guess. The
reader model is *asked* to notice this, but on our first real run it didn't,
so this module checks every "weekday + date" in the sender's own text with
the calendar. A mismatch (or a date that doesn't exist, like 31 November)
marks the matching proposed times AMBIGUOUS, and `context.resolve()` refuses
to book or confirm an AMBIGUOUS time.

Only the sender's new text is checked: quoted lines ("> ...") and anything
after an "On ... wrote:" line are skipped, so quoting an old message (or
Leash's own question) never re-triggers the check.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_WD_INDEX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_MONTH_INDEX = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}

_WD = (r"\b(?P<wd>mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?"
       r"|sat(?:urday)?|sun(?:day)?)\b\.?")
_MON = (r"\b(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
        r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?")
_DAY = r"(?P<day>\d{1,2})(?:st|nd|rd|th)?\b"
_YEAR = r"(?:,?\s+(?P<year>\d{4})\b)?"

PATTERNS = [re.compile(p, re.I) for p in (
    rf"{_WD},?\s+(?:the\s+)?{_DAY}(?:\s+of)?\s+{_MON}{_YEAR}",       # Thursday 02 December (2026)
    rf"{_WD},?\s+{_MON}\s+{_DAY}{_YEAR}",                            # Thursday, December 2nd
    rf"\b{_DAY}\s+{_MON}{_YEAR}\s*\(\s*{_WD}\s*\)",                  # 2 December (Thursday)
    rf"{_MON}\s+{_DAY}{_YEAR}\s*\(\s*{_WD}\s*\)",                    # December 2 (Thursday)
    rf"{_WD},?\s+(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})\b",                # Thursday 2026-12-02
    rf"\b(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})\s*\(\s*{_WD}\s*\)",        # 2026-12-02 (Thursday)
)]
_REPLY_CUT = re.compile(r"^\s*(?:on\s.{3,200}\swrote:|-{2,}\s*original message\s*-{2,})\s*$", re.I | re.M)


@dataclass(frozen=True)
class DateCheck:
    quote: str             # exactly what the sender wrote (letters, digits and spaces only)
    stated: int            # the weekday they named, 0 = Monday
    when: date | None      # the date they named, or None if it doesn't exist

    @property
    def problem(self) -> str:
        if self.when is None:
            return f'You wrote "{self.quote}", but that date does not exist.'
        return f'You wrote "{self.quote}", but {self.when:%d %B %Y} is a {WEEKDAYS[self.when.weekday()]}.'

    def near(self) -> set[date]:
        """Dates a reader might have taken this to mean: the date itself, or the named weekday close to it."""
        if self.when is None:
            return set()
        out = {self.when}
        for k in range(-3, 4):
            d = self.when + timedelta(days=k)
            if d.weekday() == self.stated:
                out.add(d)
        return out


def new_text_only(text: str) -> str:
    """Drop quoted lines and everything after the first reply header."""
    cut = _REPLY_CUT.search(text or "")
    text = text[:cut.start()] if cut else (text or "")
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(">"))


def _infer(today: date, month: int, day: int, year: int | None) -> date | None:
    if year is not None and today.year - 1 <= year <= today.year + 2:
        try:
            return date(year, month, day)
        except ValueError:
            return None
    for y in (today.year, today.year + 1):
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        # A date up to a week back still means this year ("last Monday 23 November"); older means next year.
        if d >= today - timedelta(days=7) or y == today.year + 1:
            return d
    return None


def check_dates(text: str, today: date) -> list[DateCheck]:
    """Every "weekday + date" in the text whose weekday is wrong, or whose date doesn't exist."""
    found: dict[tuple, DateCheck] = {}
    body = new_text_only(text)
    for pat in PATTERNS:
        for m in pat.finditer(body):
            stated = _WD_INDEX[m.group("wd")[:3].lower()]
            gd = m.groupdict()
            if gd.get("iso"):
                try:
                    y, mo, d = (int(x) for x in gd["iso"].split("-"))
                    when = date(y, mo, d)
                except ValueError:
                    when = None
            else:
                when = _infer(today, _MONTH_INDEX[gd["mon"][:3].lower()], int(gd["day"]),
                              int(gd["year"]) if gd.get("year") else None)
            if when is not None and when.weekday() == stated:
                continue
            quote = " ".join(re.sub(r"[^A-Za-z0-9 ,()-]", " ", m.group(0)).split())[:40]
            found.setdefault((when, stated), DateCheck(quote, stated, when))
    return list(found.values())


# ---------------------------------------------------------------------------
# Invite time zone vs. the email text
# ---------------------------------------------------------------------------
# Words people use for a time zone. Abbreviations count only in capitals ("EST", not "est.").
_ZONE_WORDS = {
    "london": "Europe/London", "uk time": "Europe/London", "british time": "Europe/London",
    "pacific time": "America/Los_Angeles", "los angeles": "America/Los_Angeles", "san francisco": "America/Los_Angeles",
    "eastern time": "America/New_York", "new york": "America/New_York",
    "india time": "Asia/Kolkata", "kolkata": "Asia/Kolkata", "mumbai": "Asia/Kolkata", "delhi": "Asia/Kolkata",
    "bengaluru": "Asia/Kolkata", "bangalore": "Asia/Kolkata",
    "paris": "Europe/Paris", "berlin": "Europe/Berlin", "amsterdam": "Europe/Amsterdam", "dubai": "Asia/Dubai",
    "singapore": "Asia/Singapore", "tokyo": "Asia/Tokyo", "sydney": "Australia/Sydney",
}
_ZONE_ABBR = {"BST": "Europe/London", "GMT": "Europe/London", "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles",
              "EST": "America/New_York", "EDT": "America/New_York", "IST": "Asia/Kolkata", "CET": "Europe/Paris",
              "CEST": "Europe/Paris", "UTC": "UTC"}
_ZONE_WORD_RE = re.compile(r"\b(" + "|".join(sorted(_ZONE_WORDS, key=len, reverse=True)) + r")\b", re.I)
_ZONE_ABBR_RE = re.compile(r"\b(" + "|".join(_ZONE_ABBR) + r")\b")


def zone_conflict(tzid: str, text: str, on: date) -> str:
    """A sentence if an invite's time zone disagrees with every zone the email text names, else "".

    Zones are compared by their UTC offset on that date, so "Paris" agrees with Europe/Berlin.
    The sentence only contains a valid zone name and a word from the list above, never other
    sender text, so it is safe to quote in a reply."""
    from datetime import datetime
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        invite_zone = ZoneInfo(tzid) if tzid else None
    except (ZoneInfoNotFoundError, ValueError):
        invite_zone = None
    if invite_zone is None:
        return ""
    named = [(m.group(1), _ZONE_WORDS[m.group(1).lower()]) for m in _ZONE_WORD_RE.finditer(new_text_only(text))]
    named += [(m.group(1), _ZONE_ABBR[m.group(1)]) for m in _ZONE_ABBR_RE.finditer(new_text_only(text))]
    if not named:
        return ""
    noon = datetime(on.year, on.month, on.day, 12)
    if any(noon.replace(tzinfo=ZoneInfo(z)).utcoffset() == noon.replace(tzinfo=invite_zone).utcoffset() for _, z in named):
        return ""
    word = named[0][0]
    return f"The invite is in {tzid} time, but the email says {word[0].upper() + word[1:]} time."
