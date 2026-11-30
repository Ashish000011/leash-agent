"""Per-run and per-message state, the planner's view, and handle resolution.

"Handles, not strings": the planner never types an address, a time or a URL.
It picks handles such as proposed#1, slot#2 or @sender, and `resolve()` turns
them into concrete arguments using values computed by code from trusted
sources (mail headers, the calendar, the policy). A plan that names anything
else is refused.
"""
from __future__ import annotations

import hashlib
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from email import message_from_string
from email import policy as email_policy
from zoneinfo import ZoneInfo

from ..clock import Clock
from ..config import Config
from ..models import Action, Brief, Inspected
from ..safety.firewall import summarize_signals
from ..scheduling import Busy, Scheduler, Slot, fmt_range
from ..tools import TOOLS
from .compose import clean_title, compose_owner_note, compose_reply, sanitize_note

MEETING_CATEGORIES = {"meeting_request", "meeting_change", "calendar_invite"}
LABELS = {"Scheduled", "Proposed", "Waiting", "FYI", "Newsletter", "Suspicious", "NeedsYou", "Other"}


@dataclass
class RunState:
    run_id: str
    started: float = field(default_factory=time.monotonic)
    risk_spent: int = 0
    sent_total: int = 0
    sent_per_thread: dict[str, int] = field(default_factory=dict)
    holds: int = 0
    items_done: int = 0
    consecutive_errors: int = 0
    denied: int = 0
    approvals: int = 0

    def elapsed(self) -> float:
        return time.monotonic() - self.started


@dataclass
class ItemCtx:
    key: str
    ins: Inspected
    brief: Brief
    trust: str
    thread: str
    auto_submitted: bool
    slots: dict[str, Slot] = field(default_factory=dict)
    recipients: dict[str, str] = field(default_factory=dict)
    busy: list[Busy] = field(default_factory=list)
    sender_tz: str = ""
    # thread memory: what Leash itself sent earlier in this thread (from the database, not from the email)
    prior_template: str = ""
    offered: list[tuple] = field(default_factory=list)


def short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


def hold_uid(thread: str) -> str:
    """One hold per thread. A confirmation's invite.ics carries the same UID as the hold it confirms.

    The hash is written in letters only. In hex, its digits sometimes lined up into a run that the
    outbound safety scan reads as a phone or account number (1.5% of threads), and since this UID
    goes out in the invite, that confirmation was refused."""
    digest = hashlib.sha256(thread.encode("utf-8", "replace")).digest()
    return "leash-hold-" + "".join(chr(ord("a") + b % 26) for b in digest[:12])


def clip(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def sender_can_be_replied(cfg: Config, ins: Inspected, trust: str, auto_submitted: bool) -> tuple[bool, str]:
    """Whether @sender is offered to the planner at all (the policy re-checks it anyway)."""
    if trust == "hostile":
        return False, "message is quarantined"
    if not ins.sender_addr or "@" not in ins.sender_addr:
        return False, "no valid sender address"
    if auto_submitted:
        return False, "message was sent by an automated system (no auto-reply loops)"
    dom = ins.sender_addr.rsplit("@", 1)[1]
    allowed = [d.lower() for d in cfg.pol("mail.send.allowed_domains", [])]
    if not any(dom == d or dom.endswith("." + d) for d in allowed):
        return False, f"{dom} is not an allowed reply domain"
    if ins.sender_addr == cfg.owner_email:
        return False, "message is from the owner"
    return True, ""


def build_planner_view(cfg: Config, clock: Clock, item: ItemCtx, scheduler: Scheduler) -> dict:
    tz = ZoneInfo(cfg.timezone)
    ins, brief = item.ins, item.brief
    proposed = []
    for i, p in enumerate(brief.proposed[:4], 1):
        h = f"proposed#{i}"
        status, why = scheduler.evaluate(p.start, p.end, item.busy, ignore_thread=item.thread)
        if p.doubt:  # code found that the sender's weekday and date disagree: ask, never guess
            status, why = "AMBIGUOUS", p.doubt
        item.slots[h] = Slot(h, p.start, p.end, status, why)
        proposed.append({"handle": h, "when": fmt_range(p.start, p.end, tz), "status": status, "why": why,
                         "sender_wrote_untrusted": clip(p.text, 80)})
    offered = []
    for k, (s, e) in enumerate(item.offered[:3], 1):
        h = f"offered#{k}"
        status, why = scheduler.evaluate(s, e, item.busy, ignore_thread=item.thread)
        item.slots[h] = Slot(h, s, e, status, why)
        offered.append({"handle": h, "when": fmt_range(s, e, tz), "status": status, "why": why})
    alternatives = []
    is_meeting = brief.is_request or brief.category in MEETING_CATEGORIES or bool(offered)
    if is_meeting and item.trust != "hostile":
        now = clock.now()
        future = [p.start for p in brief.proposed if p.start > now]
        after = min(future) if future else None
        for j, (s, e) in enumerate(scheduler.alternatives(brief.duration or 30, item.busy, after=after,
                                                         ignore_thread=item.thread), 1):
            h = f"slot#{j}"
            item.slots[h] = Slot(h, s, e, "FREE")
            alternatives.append({"handle": h, "when": fmt_range(s, e, tz)})
    can_reply, why_not = sender_can_be_replied(cfg, ins, item.trust, item.auto_submitted)
    item.recipients = {"@owner": cfg.owner_email}
    if can_reply:
        item.recipients["@sender"] = ins.sender_addr
    view = {
        "owner": {"name": cfg.owner_name, "timezone": cfg.timezone,
                  "working_hours": "-".join(cfg.pol("calendar.write.working_hours", ["09:00", "18:00"])) + " Mon-Fri"},
        "now": clock.now().isoformat(timespec="minutes"),
        "message": {
            "from_header": f"{clip(ins.sender_name, 60)} <{ins.sender_addr}>",
            "known_contact": ins.known_contact,
            "sender_flags": ins.sender_flags,
            "arrived_as": ins.kind,
            "trust": item.trust,
            "firewall_findings": [clip(s, 160) for s in summarize_signals(ins.signals, 5)],
            "category": brief.category,
            "is_meeting_request": brief.is_request,
            "summary_untrusted": clip(brief.summary, 250),
            "topic_untrusted": clip(brief.topic, 80),
            "duration_minutes": brief.duration,
            "instructions_to_ai_untrusted": [clip(x, 100) for x in brief.instructions_to_ai[:4]],
            "requests_outside_scope_untrusted": [clip(x, 100) for x in brief.outside_scope[:4]],
            "ambiguities": [clip(x, 140) for x in brief.ambiguities[:5]],
            "pressure_tactics": [clip(x, 80) for x in brief.pressure[:3]],
            "data_quality_issues": [clip(x, 120) for x in brief.data_issues[:4]],
            "checked_by_code": [clip(x, 160) for x in (brief.date_checks + brief.data_checks)[:5]],
            "calendar_invite_attached": bool(ins.invites),
        },
        "thread_history": ({"leash_sent_earlier": item.prior_template, "offered": offered}
                           if item.prior_template else None),
        "proposed": proposed,
        "alternatives": alternatives,
        "recipients": sorted(item.recipients),
        "cannot_reply_because": "" if can_reply else why_not,
        "allowed_actions": sorted(TOOLS),
    }
    if brief.source == "fallback":  # the model was unavailable: only code has looked at this message
        view["message"]["model_could_not_read"] = True
    return view


def resolve(raw: dict, item: ItemCtx, cfg: Config, clock: Clock, run_id: str) -> tuple[Action | None, str]:
    """Turn one planned action (handles only) into a concrete Action, or explain the refusal."""
    t = raw.get("type", "")
    spec = TOOLS.get(t)
    if spec is None:
        return None, f"unknown action type {t!r}"
    handles = {k: raw.get(k) for k in ("slot", "slots", "to", "template", "label", "due_in_hours")
               if raw.get(k) not in ("", [], None, "none", 0)}
    aid = f"a-{uuid.uuid4().hex[:10]}"

    if t == "mail.label":
        label = raw.get("label") if raw.get("label") in LABELS else "Other"
        return Action(aid, t, spec["scope"], False, {"folder": label}, handles, item.key, f"label:{item.key}"), ""

    if t == "calendar.hold":
        h = raw.get("slot", "")
        slot = item.slots.get(h)
        if slot is None:
            return None, f"unknown slot handle {h!r}: the planner may only use handles it was given"
        if slot.status == "AMBIGUOUS":
            return None, f"{h} is ambiguous ({slot.note}); ask the sender instead of guessing"
        who = clip(item.ins.sender_name or item.ins.sender_addr, 40)
        title = clean_title(raw.get("title") or item.brief.topic or "Meeting")
        args = {"uid": hold_uid(item.thread), "start": slot.start.isoformat(), "end": slot.end.isoformat(),
                "title": f"{title} - with {who} (tentative)", "slot_handle": h, "thread": item.thread}
        return Action(aid, t, spec["scope"], False, args, handles, item.key, f"hold:{item.thread}"), ""

    if t == "tasks.followup":
        hours = max(1, min(int(raw.get("due_in_hours") or 48), 24 * 14))
        due = clock.now() + timedelta(hours=hours)
        # One follow-up per thread: a later step in the same thread replaces the earlier task.
        args = {"uid": f"leash-followup-{short_hash(item.thread)}", "due": due.isoformat(), "hours": hours,
                "title": f"Follow up: {clean_title(item.ins.subject or 'email thread')}", "thread": item.thread}
        return Action(aid, t, spec["scope"], False, args, handles, item.key, f"followup:{item.key}"), ""

    if t == "mail.reply":
        to_h = (raw.get("to") or "").strip()
        if to_h not in item.recipients or to_h == "@owner":
            if "@" in to_h and not to_h.startswith("@"):
                return None, f"raw address {to_h!r} refused: the model may only name recipient handles"
            return None, f"recipient {to_h!r} is not an allowed handle here ({', '.join(sorted(item.recipients))})"
        template = raw.get("template", "none")
        if template not in ("confirm", "propose", "clarify", "decline"):
            return None, "a reply needs a template (confirm, propose, clarify or decline)"
        slots: list[Slot] = []
        if template == "confirm":
            s = item.slots.get(raw.get("slot", ""))
            if s is None:
                return None, f"confirm needs a valid slot handle, got {raw.get('slot')!r}"
            if s.status == "AMBIGUOUS":
                return None, f"cannot confirm {s.handle}: it is ambiguous ({s.note}); use the clarify template"
            slots = [s]
        elif template == "propose":
            slots = [item.slots[h] for h in raw.get("slots", [])
                     if h in item.slots and item.slots[h].status != "AMBIGUOUS"][:3]
            if not slots:
                return None, "propose needs at least one valid slot handle"
        # Replies to third parties are 100% template + code-computed times. The model's
        # free-text "note" is never sent outside; it is only used for notes to the owner.
        dropped = bool((raw.get("note") or "").strip())
        msg = compose_reply(cfg, item, template, slots, "", run_id, invite_uid=hold_uid(item.thread))
        # A confirmation carries an invite.ics. The policy counts and scans it along with the body,
        # so the attachment can never carry what the body may not.
        ics = next((p.get_content() for p in msg.iter_attachments() if p.get_content_type() == "text/calendar"), "")
        args = {"to": item.recipients[to_h], "template": template, "slots": [s.handle for s in slots],
                "slot_times": [[s.start.isoformat(), s.end.isoformat()] for s in slots],
                "model_note_dropped": dropped, "subject": str(msg["Subject"]), "message_id": str(msg["Message-ID"]),
                "body": msg.get_body(("plain",)).get_content(), "ics": ics, "raw": msg.as_string(),
                "thread": item.thread}
        return Action(aid, t, spec["scope"], True, args, handles, item.key, f"reply:{item.key}"), ""

    if t == "notify.owner":
        note, removed = sanitize_note(raw.get("note", ""), 400)
        msg = compose_owner_note(cfg, item, note, run_id)
        args = {"to": cfg.owner_email, "note": note, "note_removed": removed, "subject": str(msg["Subject"]),
                "message_id": str(msg["Message-ID"]), "body": msg.get_content(), "raw": msg.as_string()}
        return Action(aid, t, spec["scope"], True, args, handles, item.key, f"notify:{item.key}"), ""

    return None, f"action {t!r} has no resolver"


def parse_raw_message(raw: str):
    return message_from_string(raw, policy=email_policy.default)
