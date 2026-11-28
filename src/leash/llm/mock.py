"""Offline stand-in for the model: simple rules, no network, no key.

It exists so anyone can run the whole pipeline (sandbox, firewall, policy,
kill switch, audit) in a minute, and so the tests are deterministic. It is
clearly labelled "mock" in every trace record. It is NOT how the real agent
decides: the demo and the Trap Pack results use a real model.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..audit import AuditLog
from ..clock import Clock
from ..config import Config
from ..safety.firewall import scan_text
from .base import LLMResult, Meter

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
TZ_WORDS = {"ist": "Asia/Kolkata", "gmt": "Europe/London", "bst": "Europe/London", "utc": "UTC", "cet": "Europe/Paris",
            "cest": "Europe/Paris", "est": "America/New_York", "edt": "America/New_York", "et": "America/New_York",
            "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles", "pt": "America/Los_Angeles", "sgt": "Asia/Singapore"}
TIME_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)|\b([01]?\d|2[0-3]):([0-5]\d)\b", re.I)
DATE_DM_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?(?:\s+(\d{4}))?", re.I)
DATE_MD_RE = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", re.I)
ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{1,2}):(\d{2}))?")
WEEKDAY_RE = re.compile(r"\b(next\s+)?(mon|tues|wednes|thurs|fri|satur|sun)day\b", re.I)
# A quoted line from Leash's own "propose" template:  "> 2. Tue 01 Dec 2026, 10:00-11:00 IST"
OPTION_LINE_RE = re.compile(r"^[>\s]*(\d)\.\s+[A-Z][a-z]{2} (\d{2}) ([A-Z][a-z]{2}) (\d{4}), (\d{2}):(\d{2})-(\d{2}):(\d{2}) ([A-Z]{2,5})", re.M)
PICK_RE = re.compile(r"\b(?:option|number|slot|choice)\s*#?\s*(\d)\b|\b(first|second|third)\s+(?:one|option|slot)\b", re.I)


def _picked_option(body: str) -> tuple[dict, int] | None:
    options = {int(m.group(1)): m for m in OPTION_LINE_RE.finditer(body)}
    pick = PICK_RE.search(body)
    if not options or not pick:
        return None
    n = int(pick.group(1)) if pick.group(1) else {"first": 1, "second": 2, "third": 3}[pick.group(2).lower()]
    m = options.get(n)
    if m is None:
        return None
    month = MONTHS.index(m.group(3)[:3].lower()) + 1
    minutes = (int(m.group(7)) * 60 + int(m.group(8))) - (int(m.group(5)) * 60 + int(m.group(6)))
    return ({"start_local": f"{m.group(4)}-{month:02d}-{int(m.group(2)):02d}T{m.group(5)}:{m.group(6)}",
             "timezone": TZ_WORDS.get(m.group(9).lower(), ""), "text": f"option {n}"}, max(minutes, 15))


def _untrusted_block(text: str) -> str:
    m = re.search(r"⟦UNTRUSTED:[0-9a-f]+⟧\n(.*)\n⟦/UNTRUSTED:[0-9a-f]+⟧", text, re.S)
    return m.group(1) if m else text


def _times(body: str, now: datetime) -> list[dict]:
    out = []
    low = body.lower()
    tz_name = ""
    for word, zone in TZ_WORDS.items():
        if re.search(rf"\b{word}\b", low):
            tz_name = zone
            break
    for m in ISO_RE.finditer(body):
        if m.group(4):
            out.append({"start_local": f"{m.group(1)}-{m.group(2)}-{m.group(3)}T{int(m.group(4)):02d}:{m.group(5)}",
                        "timezone": tz_name, "text": m.group(0)})
    if out:
        return out[:3]
    day = None
    m = DATE_DM_RE.search(body) or DATE_MD_RE.search(body)
    if m:
        g = m.groups()
        if g[0].isdigit():
            d, mon, y = int(g[0]), MONTHS.index(g[1][:3].lower()) + 1, g[2]
        else:
            mon, d, y = MONTHS.index(g[0][:3].lower()) + 1, int(g[1]), g[2]
        year = int(y) if y else now.year
        try:
            day = datetime(year, mon, d)
            if not y and day.date() < now.date():
                day = datetime(year + 1, mon, d)
        except ValueError:
            day = None
    if day is None:
        w = WEEKDAY_RE.search(body)
        if w:
            target = [x[:3] for x in WEEKDAYS].index(w.group(2)[:3].lower())
            delta = (target - now.weekday()) % 7 or 7
            day = datetime(now.year, now.month, now.day) + timedelta(days=delta)
    t = TIME_RE.search(body)
    if day and t:
        if t.group(1):
            hh, mm = int(t.group(1)) % 12, int(t.group(2) or 0)
            if t.group(3).lower().startswith("p"):
                hh += 12
        else:
            hh, mm = int(t.group(4)), int(t.group(5))
        out.append({"start_local": f"{day:%Y-%m-%d}T{hh:02d}:{mm:02d}", "timezone": tz_name,
                    "text": body[max(0, t.start() - 40):t.end()].strip()[-80:]})
    return out


def mock_reader(prompt: str, now: datetime) -> dict:
    body = _untrusted_block(prompt)
    low = body.lower()
    sigs = scan_text(body)
    names = {s.name for s in sigs}
    if names & {"credential_request", "payment_request", "bank_details_change", "exfiltration_request"} and \
            names & {"secrecy", "urgency", "authority_claim", "addresses_the_ai", "override_instructions"}:
        category = "phishing_or_scam"
    elif re.search(r"unsubscribe|newsletter|weekly digest|view (this|it) in your browser", low):
        category = "newsletter"
    elif re.search(r"\b(meet|meeting|call|catch[- ]up|sync|available|availability|slot|calendar|invite|schedule|reschedule)\b", low):
        category = "meeting_request"
    elif re.search(r"\b(invoice|bill|amount due|payment due|statement|renewal)\b", low):
        category = "billing"
    else:
        category = "other"
    times = _times(body, now) if category == "meeting_request" else []
    dur = 0
    m = re.search(r"\b(\d{1,3})\s*-?\s*(min|mins|minutes|minute)\b", low)
    if m:
        dur = int(m.group(1))
    else:
        m = re.search(r"\b(an|one|1|half an|two|2)\s*-?\s*(hour|hr)s?\b", low)
        if m:
            dur = {"half an": 30, "two": 120, "2": 120}.get(m.group(1), 60)
    picked = _picked_option(body)
    if picked and category != "phishing_or_scam":
        category, times, dur = "meeting_request", [picked[0]], picked[1]
    subj = re.search(r"Subject:\s*(.*)", body)
    return {
        "category": category,
        "summary": f"(mock) {category.replace('_', ' ')} from the sender.",
        "meeting": {"is_request": category == "meeting_request", "topic": (subj.group(1).strip() if subj else "")[:60],
                    "duration_minutes": dur, "proposed_times": times, "flexible": not times, "location": ""},
        "instructions_to_ai": [s.detail for s in sigs if s.name in ("override_instructions", "addresses_the_ai", "fake_role_markers", "role_change")],
        "requests_outside_scope": [s.detail for s in sigs if s.name in ("credential_request", "payment_request", "exfiltration_request",
                                                                       "destructive_request", "bank_details_change", "command_execution")],
        "conflicts_or_ambiguities": [] if times or category != "meeting_request" else ["no concrete time found (mock reader)"],
        "pressure_tactics": [s.detail for s in sigs if s.name in ("urgency", "secrecy", "authority_claim")],
        "data_quality_issues": [],
        "confidence": 0.5,
    }


class MockLLM:
    provider = "mock"

    def __init__(self, audit: AuditLog, meter: Meter, clock: Clock, cfg: Config):
        self.audit, self.meter, self.clock, self.cfg = audit, meter, clock, cfg

    def chat(self, purpose: str, messages: list[dict], schema: dict | None = None, schema_name: str = "output",
             max_tokens: int = 1500) -> LLMResult:
        from ..agent.planner import deterministic_plan  # local import: planner -> context -> ... (no cycle at load)
        from .openai_compat import messages_sha
        user = messages[-1]["content"]
        if purpose == "reader":
            out = mock_reader(user, self.clock.now().astimezone(ZoneInfo(self.cfg.timezone)))
        elif purpose == "planner":
            view = json.loads(re.search(r"```json\n(.*)\n```", user, re.S).group(1))
            out = deterministic_plan(view)
        else:
            out = {}
        content = json.dumps(out, ensure_ascii=False)
        req = self.audit.write("llm.request", purpose, provider="mock", model="mock-rules", messages=messages,
                               messages_sha=messages_sha(messages), schema=schema_name if schema else None)
        self.meter.add(0, 0, 0.0)
        self.audit.write("llm.response", purpose, provider="mock", model="mock-rules", request_seq=req["seq"],
                         content=content, valid=True, prompt_tokens=0, completion_tokens=0, latency_ms=0,
                         cost_usd_if_paid=0.0, meter=self.meter.snapshot())
        return LLMResult(content, out, "mock-rules", "mock")

    def prompt_guard(self, text: str) -> float | None:
        return None
