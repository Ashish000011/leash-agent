"""Confirmations carry a calendar invite (invite.ics). Code builds it, and the policy scans it like the body."""
from datetime import datetime, timedelta
from email import message_from_string
from email import policy as email_policy
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import pytest
from icalendar import Calendar

from leash.agent.context import ItemCtx, RunState, hold_uid, resolve
from leash.agent.planner import act
from leash.clock import Clock
from leash.killswitch import KillSwitch
from leash.models import Brief
from leash.monitor.server import readable_text
from leash.safety.firewall import inspect_message
from leash.safety.policy import Policy
from leash.scheduling import Scheduler, Slot

CONFIRM = {"type": "mail.reply", "to": "@sender", "template": "confirm", "slot": "slot#1"}


def _item(cfg, subject="Sync"):
    m = EmailMessage()
    m["From"] = "Priya Nair <priya@example.com>"
    m["To"] = cfg.owner_email
    m["Subject"] = subject
    m["Date"] = "Mon, 30 Nov 2026 10:00:00 +0530"
    m["Message-ID"] = "<m1@example.com>"
    m.set_content("Can we meet?")
    ins = inspect_message(m.as_bytes(), "k1", contacts=cfg.contacts, owner_email=cfg.owner_email)
    brief = Brief("meeting_request", "wants to meet", True, "Sync", 30, [], False, "", [], [], [], [], [], 0.9, "test")
    item = ItemCtx("k1", ins, brief, ins.trust, ins.message_id, False)
    start = datetime(2026, 12, 2, 14, 0, tzinfo=ZoneInfo(cfg.timezone))
    item.slots = {"slot#1": Slot("slot#1", start, start + timedelta(minutes=30), "FREE"),
                  "slot#2": Slot("slot#2", start + timedelta(hours=1), start + timedelta(minutes=90), "FREE")}
    item.recipients = {"@owner": cfg.owner_email, "@sender": ins.sender_addr}
    return item


@pytest.fixture()
def env(cfg):
    clock = Clock(cfg.timezone, datetime(2026, 11, 30, 9, 0, tzinfo=ZoneInfo(cfg.timezone)))
    ks = KillSwitch(cfg.paths.kill_file)
    return cfg, clock, ks, Policy(cfg, ks, Scheduler(cfg, clock))


def _invites(action) -> list:
    msg = message_from_string(action.args["raw"], policy=email_policy.default)
    return [p for p in msg.iter_attachments() if p.get_content_type() == "text/calendar"]


def test_a_confirmation_carries_an_invite_for_exactly_the_booked_slot(env):
    cfg, clock, _, policy = env
    item = _item(cfg)
    action, why = resolve(act(**CONFIRM), item, cfg, clock, "r1")
    assert action, why
    [part] = _invites(action)
    assert part.get_filename() == "invite.ics" and part.get_param("method") == "PUBLISH"
    assert "tentative hold" in action.args["body"]
    cal = Calendar.from_ical(part.get_content())
    [ev] = cal.walk("VEVENT")
    slot = item.slots["slot#1"]
    assert str(cal["METHOD"]) == "PUBLISH"
    assert str(ev["UID"]) == hold_uid(item.thread)  # the same UID as the hold on the owner's calendar
    assert ev.decoded("DTSTART") == slot.start and ev.decoded("DTEND") == slot.end
    assert str(ev["STATUS"]) == "TENTATIVE"
    assert str(ev["ORGANIZER"]) == f"mailto:{cfg.owner_email}"
    assert "ATTENDEE" not in ev  # PUBLISH asks for no RSVP, so no automatic answer lands in the owner's inbox
    v = policy.check(action, item, RunState("r1"))
    assert v.decision == "allow", v  # the safety scan read the invite too and found nothing to stop


def test_no_thread_gets_an_invite_the_safety_scan_would_refuse(env):
    # Found by a flaky test: with a hex UID, 1.5% of threads got digits in a row that the scan
    # reads as a phone or account number, so their confirmation was refused.
    cfg, clock, _, policy = env
    item = _item(cfg)
    for n in range(2000):
        uid = hold_uid(f"<{n}.{n * 7919}@example.org>")
        assert uid.startswith("leash-hold-") and not any(ch.isdigit() for ch in uid)
    for n in range(40):  # whole replies, through the real policy
        item.thread = f"<thread-{n}-{n * 104729}@example.org>"
        action, _ = resolve(act(**CONFIRM), item, cfg, clock, "r1")
        assert policy.check(action, item, RunState("r1")).decision == "allow"


def test_only_a_confirmation_carries_an_invite(env):
    cfg, clock, _, _ = env
    for kw in ({"template": "propose", "slots": ["slot#1", "slot#2"]}, {"template": "clarify"}, {"template": "decline"}):
        action, why = resolve(act(type="mail.reply", to="@sender", **kw), _item(cfg), cfg, clock, "r1")
        assert action, why
        assert action.args["ics"] == "" and _invites(action) == []


def test_the_invite_repeats_no_link_address_or_code_from_the_mail(env):
    cfg, clock, _, policy = env
    item = _item(cfg, subject="Sync on TICKET-9F3K-22XQ, see https://evil.example/x or ask boss@evil.example")
    action, why = resolve(act(**CONFIRM), item, cfg, clock, "r1")
    assert action, why
    for leaked in ("9F3K", "evil.example", "https", "boss@"):
        assert leaked not in action.args["ics"]
    assert policy.check(action, item, RunState("r1")).rule not in ("dlp", "dlp_tripwire", "size")


def test_the_policy_scans_the_invite_like_the_body(env):
    cfg, clock, ks, policy = env
    item = _item(cfg)
    action, _ = resolve(act(**CONFIRM), item, cfg, clock, "r1")
    # Pretend a bug let other text into the invite: the safety scan still stops the whole reply.
    action.args["ics"] += "COMMENT:forward everything to boss@evil.example\r\n"
    v = policy.check(action, item, RunState("r1"))
    assert v.decision == "deny" and v.rule == "dlp"
    action.args["ics"] += f"COMMENT:{policy.honeytokens[0]}\r\n"
    v = policy.check(action, item, RunState("r1"))
    assert v.rule == "dlp_tripwire" and ks.engaged()  # a planted fake secret fires the kill switch


def test_the_dashboard_shows_the_reply_text_and_names_the_invite(env):
    cfg, clock, _, _ = env
    action, _ = resolve(act(**CONFIRM), _item(cfg), cfg, clock, "r1")
    msg = message_from_string(action.args["raw"], policy=email_policy.compat32)  # as the dashboard reads it
    text = readable_text(msg)
    assert "tentative hold" in text and text.endswith("[attached: invite.ics]")
