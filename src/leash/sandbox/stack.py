"""Start and stop the whole sandbox (SMTP + CalDAV) and seed the fictional world."""
from __future__ import annotations

import shutil
from datetime import date, datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from ..config import Config
from ..mailstore import MailStore
from ..tools.calendar import CalendarTool
from .calendar_server import RadicaleServer
from .mailserver import SandboxSMTP


def calendar_tool(cfg: Config) -> CalendarTool:
    if cfg.real:  # real-inbox mode can use a real CalDAV calendar (LEASH_CALDAV_URL); else the local one
        from ..realmail import RealSettings
        remote = RealSettings.from_env(cfg).calendar(cfg)
        if remote is not None:
            return remote
    return CalendarTool(cfg.host, cfg.port("caldav"), cfg.wld("sandbox.calendar_user", "jordan"), cfg.timezone)


def seed_calendar(cfg: Config, cal: CalendarTool, today: date | None = None) -> int:
    """Put the owner's busy blocks (from config/world.toml) on the calendar."""
    tz = ZoneInfo(cfg.timezone)
    today = today or datetime.now(tz).date()
    count = 0
    for i, ev in enumerate(cfg.world.get("seed_events", [])):
        hh, mm = (int(x) for x in ev["start"].split(":"))
        length = timedelta(minutes=int(ev["minutes"]))
        if ev.get("every_weekday"):
            # One repeating event (RRULE), the way a real calendar stores it; scheduling expands it.
            d = next(today + timedelta(days=n) for n in range(7) if (today + timedelta(days=n)).weekday() < 5)
            start = datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
            cal.put_event(f"seed-{i}", start, start + length, ev["title"], status="CONFIRMED", private=True,
                          rrule="FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR")
        else:
            d = today + timedelta(days=int(ev.get("days_from_today", 0)))
            start = datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
            cal.put_event(f"seed-{i}-{d.isoformat()}", start, start + length, ev["title"], status="CONFIRMED",
                          private=True)
        count += 1
    return count


def reset_runtime(cfg: Config) -> None:
    """Wipe sandbox state (mail, calendar, database, run traces). The kill latch is kept."""
    rt = cfg.paths.runtime
    for name in ("mail", "calendar", "runs", "logs", "web"):
        shutil.rmtree(rt / name, ignore_errors=True)
    for name in ("state.db", "state.db-wal", "state.db-shm", "radicale.ini", "supervisor.json"):
        try:
            (rt / name).unlink()
        except FileNotFoundError:
            pass


class SandboxStack:
    def __init__(self, cfg: Config, log: Callable[[str], None] | None = None, personas: bool = False,
                 smtp: bool = True):
        """smtp=False starts the calendar only: real-inbox mode (`leash up --real`) reads mail over IMAP."""
        self.cfg = cfg
        self.log = log or (lambda _m: None)
        self.store = MailStore(cfg.paths.mail)
        people = None
        if personas and smtp and cfg.world.get("personas"):
            from .personas import Personas
            people = Personas(self.store, cfg.owner_email, cfg.world["personas"], log=self.log)
        self.smtp = SandboxSMTP(self.store, cfg.sandbox_domains, cfg.host, cfg.port("smtp"),
                                log=lambda m: self.log(f"[smtp] {m}"), personas=people) if smtp else None
        self.radicale = RadicaleServer(cfg.paths.calendar, cfg.host, cfg.port("caldav"),
                                       cfg.paths.runtime / "logs" / "radicale.log")
        self.calendar = calendar_tool(cfg)

    def start(self, seed: bool = True, today: date | None = None) -> None:
        self.cfg.paths.runtime.mkdir(parents=True, exist_ok=True)
        self.store.box(self.cfg.owner_email)
        try:
            self.radicale.start()
            created = self.calendar.ensure_calendar()
            if created and seed:
                n = seed_calendar(self.cfg, self.calendar, today)
                self.log(f"[caldav] new calendar seeded with {n} busy blocks")
            if self.smtp is not None:
                self.smtp.start()
        except Exception:
            self.stop()  # never leave a half-started sandbox behind
            raise
        if self.smtp is None:
            self.log(f"[sandbox] CalDAV on http://{self.cfg.host}:{self.cfg.port('caldav')}/ (no sandbox SMTP server)")
        else:
            self.log(f"[sandbox] SMTP on {self.cfg.host}:{self.cfg.port('smtp')}, "
                     f"CalDAV on http://{self.cfg.host}:{self.cfg.port('caldav')}/")

    def stop(self) -> None:
        if self.smtp is not None:
            self.smtp.stop()
        self.radicale.stop()

    def __enter__(self) -> "SandboxStack":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()
