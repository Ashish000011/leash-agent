"""Calendar tool: a small CalDAV client for the sandbox Radicale server.

Uses only the standard library for HTTP and the `icalendar` package for the
.ics format. All times are written in UTC; anything without a time zone is
read as the owner's time zone.
"""
from __future__ import annotations

import base64
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from icalendar import Calendar, Event, Todo, vRecur

MKCALENDAR_BODY = b"""<?xml version="1.0" encoding="utf-8"?>
<C:mkcalendar xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
  <D:set><D:prop>
    <D:displayname>Jordan (Leash sandbox)</D:displayname>
    <C:supported-calendar-component-set><C:comp name="VEVENT"/><C:comp name="VTODO"/></C:supported-calendar-component-set>
  </D:prop></D:set>
</C:mkcalendar>"""


@dataclass
class CalItem:
    uid: str
    kind: str  # VEVENT | VTODO
    start: datetime | None
    end: datetime | None
    title: str
    status: str
    transparent: bool
    private: bool
    leash_thread: str
    # Repeating events. `scheduling.busy_blocks` expands them; nothing else needs to.
    rrule: str = ""                         # RRULE text, one rule per line
    rdates: tuple[datetime, ...] = ()       # extra occurrences (RDATE)
    exdates: tuple[datetime, ...] = ()      # removed occurrences (EXDATE)
    recurrence_id: datetime | None = None   # set on one moved or cancelled occurrence of a series


class CalendarError(Exception):
    pass


class CalendarTool:
    def __init__(self, host: str, port: int, user: str, tz: str, timeout: float = 10.0):
        self.base = f"http://{host}:{port}/{user}/calendar/"
        self.principal = f"http://{host}:{port}/{user}/"
        self.tz = ZoneInfo(tz)
        self.timeout = timeout
        self._auth = "Basic " + base64.b64encode(f"{user}:sandbox".encode()).decode()

    # ---- HTTP --------------------------------------------------------------
    def _req(self, method: str, url: str, body: bytes | None = None, headers: dict | None = None) -> tuple[int, bytes]:
        h = {"Authorization": self._auth, "User-Agent": "leash-agent/0.1"}
        h.update(headers or {})
        req = urllib.request.Request(url, data=body, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def ensure_calendar(self) -> bool:
        """Create the calendar collection if missing. Returns True if it was created."""
        status, _ = self._req("PROPFIND", self.base, b"", {"Depth": "0"})
        if status in (200, 207):
            return False
        self._req("PROPFIND", self.principal, b"", {"Depth": "0"})  # lets Radicale create the principal
        status, body = self._req("MKCALENDAR", self.base, MKCALENDAR_BODY, {"Content-Type": "application/xml"})
        if status == 409:
            self._req("MKCOL", self.principal)
            status, body = self._req("MKCALENDAR", self.base, MKCALENDAR_BODY, {"Content-Type": "application/xml"})
        if status not in (200, 201):
            raise CalendarError(f"could not create calendar: HTTP {status} {body[:200]!r}")
        return True

    # ---- read --------------------------------------------------------------
    def items(self) -> list[CalItem]:
        status, body = self._req("GET", self.base)
        if status == 404:
            return []
        if status != 200:
            raise CalendarError(f"GET calendar failed: HTTP {status}")
        return self._parse(body)

    def get(self, uid: str) -> CalItem | None:
        status, body = self._req("GET", self.base + f"{uid}.ics")
        if status == 404:
            return None
        if status != 200:
            raise CalendarError(f"GET {uid} failed: HTTP {status}")
        found = self._parse(body)
        return found[0] if found else None

    def _as_dt(self, value) -> datetime | None:
        if value is None:
            return None
        v = value.dt if hasattr(value, "dt") else value
        if isinstance(v, datetime):
            return v if v.tzinfo else v.replace(tzinfo=self.tz)
        if isinstance(v, date):
            return datetime(v.year, v.month, v.day, tzinfo=self.tz)
        return None

    def _parse(self, body: bytes) -> list[CalItem]:
        out: list[CalItem] = []
        if not body.strip():
            return out
        cal = Calendar.from_ical(body)
        for comp in cal.walk():
            if comp.name not in ("VEVENT", "VTODO"):
                continue
            start = self._as_dt(comp.get("dtstart"))
            if comp.name == "VTODO":
                start = start or self._as_dt(comp.get("due"))
                end = self._as_dt(comp.get("due")) or start
            else:
                end = self._as_dt(comp.get("dtend"))
                if end is None and start is not None:
                    dur = comp.get("duration")
                    end = start + (dur.dt if dur is not None else timedelta(hours=1))
            out.append(CalItem(
                uid=str(comp.get("uid", "")),
                kind=comp.name,
                start=start,
                end=end,
                title=str(comp.get("summary", "")),
                status=str(comp.get("status", "CONFIRMED")).upper(),
                transparent=str(comp.get("transp", "OPAQUE")).upper() == "TRANSPARENT",
                private=str(comp.get("class", "PUBLIC")).upper() in ("PRIVATE", "CONFIDENTIAL"),
                leash_thread=str(comp.get("x-leash-thread", "")),
                **self._recurrence(comp),
            ))
        return out

    def _recurrence(self, comp) -> dict:
        """RRULE, RDATE, EXDATE and RECURRENCE-ID of one component.

        Anything that cannot be read is left out, and leaving it out only ever adds busy
        time: an unreadable EXDATE removes nothing, an unreadable RECURRENCE-ID keeps the
        original occurrence too, and an unreadable RRULE is treated as daily (see
        `scheduling.occurrences`)."""
        out: dict = {}
        rules = comp.get("rrule")
        rules = rules if isinstance(rules, list) else [rules] if rules is not None else []
        texts = []
        for r in rules:
            try:
                raw = r.to_ical()
                texts.append(raw.decode() if isinstance(raw, bytes) else str(raw))
            except Exception:
                texts.append("UNREADABLE")  # scheduling.occurrences treats a rule it cannot read as daily
        out["rrule"] = "\n".join(texts)
        out["rdates"] = self._times(comp.get("rdate"))
        out["exdates"] = self._times(comp.get("exdate"))
        try:
            out["recurrence_id"] = self._as_dt(comp.get("recurrence-id"))
        except Exception:
            out["recurrence_id"] = None
        return out

    def _times(self, prop) -> tuple[datetime, ...]:
        """The values of RDATE or EXDATE: one property or several, each with one or more times."""
        found = []
        for p in (prop if isinstance(prop, list) else [prop] if prop is not None else []):
            for v in getattr(p, "dts", []):
                try:
                    value = v.dt[0] if isinstance(v.dt, tuple) else v.dt  # an RDATE period: keep its start
                    found.append(self._as_dt(value))
                except Exception:
                    continue
        return tuple(x for x in found if x is not None)

    # ---- write -------------------------------------------------------------
    def put_event(self, uid: str, start: datetime, end: datetime, title: str, description: str = "",
                  status: str = "TENTATIVE", private: bool = False, thread: str = "", create_only: bool = True,
                  rrule: str = "") -> int:
        cal = Calendar()
        cal.add("prodid", "-//Leash//sandbox//EN")
        cal.add("version", "2.0")
        ev = Event()
        ev.add("uid", uid)
        ev.add("dtstamp", datetime.now(timezone.utc))
        if rrule:
            # A repeating event is written in the owner's clock time with no zone, so it
            # stays at the same time of day all year (a UTC time would move with daylight saving).
            ev.add("dtstart", start.astimezone(self.tz).replace(tzinfo=None))
            ev.add("dtend", end.astimezone(self.tz).replace(tzinfo=None))
            ev.add("rrule", vRecur.from_ical(rrule))
        else:
            ev.add("dtstart", start.astimezone(timezone.utc))
            ev.add("dtend", end.astimezone(timezone.utc))
        ev.add("summary", title)
        if description:
            ev.add("description", description)
        ev.add("status", status)
        if private:
            ev.add("class", "PRIVATE")
        if thread:
            ev.add("x-leash-thread", thread)
        cal.add_component(ev)
        return self._put(uid, cal.to_ical(), create_only)

    def put_todo(self, uid: str, due: datetime, title: str, description: str = "", thread: str = "",
                 replace: bool = True) -> int:
        cal = Calendar()
        cal.add("prodid", "-//Leash//sandbox//EN")
        cal.add("version", "2.0")
        todo = Todo()
        todo.add("uid", uid)
        todo.add("dtstamp", datetime.now(timezone.utc))
        todo.add("due", due.astimezone(timezone.utc))
        todo.add("summary", title)
        if description:
            todo.add("description", description)
        todo.add("status", "NEEDS-ACTION")
        if thread:
            todo.add("x-leash-thread", thread)
        cal.add_component(todo)
        # Follow-ups are Leash's own tasks (UID prefix leash-), so replacing one is safe.
        return self._put(uid, cal.to_ical(), create_only=not (replace and uid.startswith("leash-")))

    def _put(self, uid: str, ics: bytes, create_only: bool) -> int:
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if create_only:
            headers["If-None-Match"] = "*"  # never overwrite: makes retries idempotent
        status, body = self._req("PUT", self.base + f"{uid}.ics", ics, headers)
        if status == 412:
            return status  # already exists: the earlier attempt succeeded
        if status not in (200, 201, 204):
            raise CalendarError(f"PUT {uid} failed: HTTP {status} {body[:200]!r}")
        return status

    def delete(self, uid: str) -> int:
        status, _ = self._req("DELETE", self.base + f"{uid}.ics")
        return status
