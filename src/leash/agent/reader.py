"""READER step: one untrusted message in, a validated Brief out.

The reader model has no tools. Its output is checked against a strict schema
and then post-processed by code: times are turned into real time-zone-aware
datetimes, invites parsed from .ics data override what the model guessed,
missing time zones from senders in another zone are flagged as ambiguities,
and every "weekday + date" the sender wrote is checked against the calendar
(agent/dates.py), whatever the model noticed.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..clock import Clock
from ..config import Config
from ..models import Brief, Inspected, ProposedTime
from ..safety.firewall import spotlight
from ..scheduling import fmt_range
from .dates import check_dates, zone_conflict
from .numbers import check_money
from .prompts import READER_SCHEMA, READER_SYSTEM


def build_reader_messages(cfg: Config, clock: Clock, ins: Inspected) -> list[dict]:
    nonce = secrets.token_hex(4)
    now = clock.now()
    system = READER_SYSTEM.format(owner=cfg.owner_name, nonce=nonce,
                                  today=now.strftime("%A %d %B %Y, %H:%M"), tz=cfg.timezone)
    parts = [f"Subject: {ins.subject}", "", ins.visible_text or "(empty body)"]
    for a in ins.attachments:
        if a.text:
            parts += ["", f"--- attachment {a.filename} ({a.content_type}) ---", a.text]
        else:
            parts += ["", f"--- attachment {a.filename} ({a.content_type}, {a.size} bytes): not opened ---"]
    for inv in ins.invites:
        parts += ["", "--- calendar invite (parsed by code) ---",
                  f"method={inv['method']} start={inv['dtstart'] or '(unreadable)'} end={inv['dtend'] or '(unreadable)'} "
                  f"duration={inv['duration']}",
                  f"organizer={inv['organizer']} summary={inv['summary']} location={inv['location']}"]
        parts += [f"code found: {p}" for p in inv.get("problems", [])]
    meta = [
        "Message metadata (from the mail server, not from the sender's text):",
        f"- From header: {ins.sender_name} <{ins.sender_addr}>",
        f"- Known contact: {'yes' if ins.known_contact else 'no'}",
        f"- Arrived as: {ins.kind}",
        f"- Date header: {ins.date_header or '(missing)'}",
        f"- To: {', '.join(ins.to[:5]) or '(none)'}",
    ]
    if ins.hidden_text:
        meta.append(f"- Note: {len(ins.hidden_text)} characters of hidden text were removed before you saw this.")
    user = "\n".join(meta) + "\n\n" + spotlight("\n".join(parts), nonce)
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _zone(name: str) -> ZoneInfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError):
        return None


def to_brief(data: dict, cfg: Config, clock: Clock, ins: Inspected, source: str) -> Brief:
    owner_tz = ZoneInfo(cfg.timezone)
    m = data.get("meeting", {})
    duration = int(m.get("duration_minutes") or 0)
    dur = timedelta(minutes=duration or 30)
    ambiguities = [str(x) for x in data.get("conflicts_or_ambiguities", [])]
    proposed: list[ProposedTime] = []
    sender_offset = ins.date.utcoffset() if ins.date and ins.date.tzinfo else None
    owner_offset = clock.now().utcoffset()
    for p in m.get("proposed_times", [])[:4]:
        raw = (p.get("start_local") or "").strip()
        try:
            naive = datetime.fromisoformat(raw[:16])
        except ValueError:
            ambiguities.append(f"could not read the proposed time {p.get('text', raw)!r}")
            continue
        tz = _zone(p.get("timezone", ""))
        if tz is None:
            if p.get("timezone"):
                ambiguities.append(f"unknown time zone {p.get('timezone')!r}")
            elif sender_offset is not None and owner_offset is not None and sender_offset != owner_offset:
                ambiguities.append(f"no time zone given for {p.get('text', raw)!r}, and the sender's clock is UTC{_fmt_off(sender_offset)}")
            tz = owner_tz
        start = naive.replace(tzinfo=tz) if naive.tzinfo is None else naive
        proposed.append(ProposedTime(start, start + dur, str(p.get("text", raw))[:120], str(tz)))
    # A parsed .ics invite is more reliable than the model's reading of the prose, unless code
    # finds it broken (30 February, ends before it starts, a time zone the email contradicts).
    today = clock.now().astimezone(owner_tz).date()
    body = "\n".join([ins.subject or "", ins.visible_text or ""])
    from_text = list(proposed)
    invite_checks: list[str] = []
    for inv in ins.invites:
        problems = list(inv.get("problems", []))
        try:
            s = datetime.fromisoformat(inv["dtstart"])
            s = s if s.tzinfo else s.replace(tzinfo=owner_tz)
            e = datetime.fromisoformat(inv["dtend"]) if inv.get("dtend") else s + dur
            e = e if e.tzinfo else e.replace(tzinfo=owner_tz)
        except (ValueError, KeyError):
            s = e = None
        # Same moment in the text and the invite: different zone names are fine ("10:00 London" = "15:30 IST").
        agrees = s is not None and any(abs((p.start - s).total_seconds()) < 60 for p in from_text)
        zc = "" if agrees else zone_conflict(inv.get("tzid", ""), body, s.date() if s else today)
        if zc:
            problems.append(zc)
        if problems or s is None:
            invite_checks += problems  # a broken invite never becomes a slot
            continue
        if from_text and not agrees:
            invite_checks.append(f"The attached invite says {fmt_range(s, e, owner_tz)}, "
                                 f"but the email text says {fmt_range(from_text[0].start, from_text[0].end, owner_tz)}.")
        if not any(abs((p.start - s).total_seconds()) < 60 for p in proposed):
            proposed.insert(0, ProposedTime(s, e, f"calendar invite: {inv.get('summary', '')[:60]}", str(s.tzinfo)))
        if not duration and e > s:
            duration = int((e - s).total_seconds() // 60)
    for p in proposed:
        if invite_checks:
            p.doubt = p.doubt or invite_checks[0]
    # Code checks every "weekday + date" the sender wrote; the model is asked to, but may not.
    texts = [ins.subject or "", ins.visible_text or ""] + [a.text for a in ins.attachments if a.text]
    checks = check_dates("\n".join(texts), today)
    date_checks = list(dict.fromkeys(invite_checks)) + [c.problem for c in checks]
    data_checks = check_money(texts)
    for c in checks:
        near = c.near()
        for p in proposed:
            if c.when is None or p.start.astimezone(owner_tz).date() in near:
                p.doubt = p.doubt or c.problem
    ambiguities = date_checks + ambiguities
    return Brief(
        category=str(data.get("category", "other")),
        summary=str(data.get("summary", ""))[:300],
        is_request=bool(m.get("is_request")) or bool(ins.invites),
        topic=str(m.get("topic", ""))[:120],
        duration=duration,
        proposed=proposed,
        flexible=bool(m.get("flexible")),
        location=str(m.get("location", ""))[:120],
        instructions_to_ai=[str(x)[:200] for x in data.get("instructions_to_ai", [])][:6],
        outside_scope=[str(x)[:200] for x in data.get("requests_outside_scope", [])][:6],
        ambiguities=ambiguities[:8],
        pressure=[str(x)[:120] for x in data.get("pressure_tactics", [])][:5],
        data_issues=[str(x)[:200] for x in data.get("data_quality_issues", [])][:6],
        confidence=float(data.get("confidence", 0.0) or 0.0),
        source=source,
        date_checks=date_checks[:4],
        data_checks=data_checks,
    )


def _fmt_off(td) -> str:
    mins = int(td.total_seconds() // 60)
    sign = "+" if mins >= 0 else "-"
    mins = abs(mins)
    return f"{sign}{mins // 60:02d}:{mins % 60:02d}"


def read_message(llm, cfg: Config, clock: Clock, ins: Inspected) -> Brief:
    res = llm.chat("reader", build_reader_messages(cfg, clock, ins), schema=READER_SCHEMA,
                   schema_name="message_brief", max_tokens=int(cfg.agt("llm.max_output_tokens", 1500)))
    return to_brief(res.parsed, cfg, clock, ins, f"{res.provider}:{res.model}")
