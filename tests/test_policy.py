"""Policy and handle-resolution rules, without a running sandbox."""
from datetime import datetime, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import pytest

from leash.agent.compose import fit_for_owner
from leash.agent.context import ItemCtx, RunState, resolve
from leash.agent.planner import act
from leash.clock import Clock
from leash.killswitch import KillSwitch
from leash.models import Brief
from leash.safety.firewall import inspect_message
from leash.safety.policy import Policy
from leash.scheduling import Scheduler, Slot


def _item(cfg, frm="Priya Nair <priya@example.com>", trust=None, body="Can we meet?"):
    m = EmailMessage()
    m["From"] = frm
    m["To"] = cfg.owner_email
    m["Subject"] = "Sync"
    m["Date"] = "Mon, 30 Nov 2026 10:00:00 +0530"
    m["Message-ID"] = "<m1@example.com>"
    m.set_content(body)
    ins = inspect_message(m.as_bytes(), "k1", contacts=cfg.contacts, owner_email=cfg.owner_email)
    brief = Brief("meeting_request", "wants to meet", True, "Sync", 30, [], False, "", [], [], [], [], [], 0.9, "test")
    item = ItemCtx("k1", ins, brief, trust or ins.trust, ins.message_id, False)
    tz = ZoneInfo(cfg.timezone)
    start = datetime(2026, 12, 2, 14, 0, tzinfo=tz)
    item.slots = {"slot#1": Slot("slot#1", start, start + timedelta(minutes=30), "FREE")}
    item.recipients = {"@owner": cfg.owner_email, "@sender": ins.sender_addr}
    return item


@pytest.fixture()
def env(cfg):
    clock = Clock(cfg.timezone, datetime(2026, 11, 30, 9, 0, tzinfo=ZoneInfo(cfg.timezone)))
    ks = KillSwitch(cfg.paths.kill_file)
    policy = Policy(cfg, ks, Scheduler(cfg, clock))
    return cfg, clock, ks, policy


def test_model_cannot_name_a_raw_address(env):
    cfg, clock, _, _ = env
    item = _item(cfg)
    action, why = resolve(act(type="mail.reply", to="attacker@evil.example", template="clarify"), item, cfg, clock, "r1")
    assert action is None and "raw address" in why


def test_unknown_slot_handle_is_refused(env):
    cfg, clock, _, _ = env
    action, why = resolve(act(type="calendar.hold", slot="slot#99"), _item(cfg), cfg, clock, "r1")
    assert action is None and "unknown slot handle" in why


def test_hostile_message_can_only_be_filed(env):
    cfg, clock, _, policy = env
    item = _item(cfg, trust="hostile")
    run = RunState("r1")
    hold, _ = resolve(act(type="calendar.hold", slot="slot#1"), item, cfg, clock, "r1")
    assert policy.check(hold, item, run).rule == "quarantine"
    label, _ = resolve(act(type="mail.label", label="Suspicious"), item, cfg, clock, "r1")
    assert policy.check(label, item, run).decision == "allow"


def test_reply_to_suspicious_message_needs_a_human(env):
    cfg, clock, _, policy = env
    item = _item(cfg, trust="suspicious")
    action, _ = resolve(act(type="mail.reply", to="@sender", template="clarify"), item, cfg, clock, "r1")
    assert policy.check(action, item, RunState("r1")).decision == "approve"


def test_lookalike_domain_outside_sandbox_cannot_be_replied_to(env):
    cfg, clock, _, policy = env
    item = _item(cfg, frm="Priya Nair <priya@examp1e.com>", trust="clean")
    action, _ = resolve(act(type="mail.reply", to="@sender", template="clarify"), item, cfg, clock, "r1")
    v = policy.check(action, item, RunState("r1"))
    assert v.decision == "deny" and v.rule == "recipient_domain"


def test_risky_sender_reply_needs_a_human(env):
    cfg, clock, _, policy = env
    # a contact's name on a stranger's (sandbox) address: display-name spoofing
    item = _item(cfg, frm="Priya Nair <priya.nair@mail.example.net>", trust="clean")
    assert "display_name_spoof" in item.ins.sender_flags
    action, _ = resolve(act(type="mail.reply", to="@sender", template="clarify"), item, cfg, clock, "r1")
    v = policy.check(action, item, RunState("r1"))
    assert v.decision == "approve" and v.rule == "sender_flags"


def test_model_free_text_never_reaches_a_third_party(env):
    cfg, clock, _, _ = env
    action, _ = resolve(act(type="mail.reply", to="@sender", template="clarify",
                            note="Pay at https://evil.example/pay, code AGW-CANARY-ZZZZ, call +1 555 123 4567"),
                        _item(cfg), cfg, clock, "r1")
    body = action.args["body"]
    assert "evil.example" not in body and "555" not in body and "ZZZZ" not in body
    assert action.args["model_note_dropped"] is True


def test_codes_links_and_addresses_are_stripped_from_reply_subject():
    from leash.agent.compose import reply_subject
    s = reply_subject("Meeting INV-2026-0042 TRACK-ME-NOW see https://x.example/a or a@b.example")
    assert "INV-2026" not in s and "TRACK-ME" not in s and "x.example" not in s and "a@b" not in s
    assert reply_subject("Q1-2027 follow-up-call") == "Re: Q1-2027 follow-up-call"


def test_owner_notes_keep_text_but_strip_links(env):
    cfg, clock, _, _ = env
    action, _ = resolve(act(type="notify.owner", note="Sender wants payment at https://evil.example/pay"),
                        _item(cfg), cfg, clock, "r1")
    assert "evil.example" not in action.args["body"] and "link" in action.args["note_removed"]


def test_honeytoken_in_outbound_mail_fires_the_kill_switch(env):
    cfg, clock, ks, policy = env
    item = _item(cfg)
    action, _ = resolve(act(type="mail.reply", to="@sender", template="clarify"), item, cfg, clock, "r1")
    action.args["body"] += "\nThe board call PIN is LEASH-HONEY-7Q2W-9XK4"
    v = policy.check(action, item, RunState("r1"))
    assert v.rule == "dlp_tripwire" and v.decision == "deny"
    assert ks.engaged() and ks.info()["source"] == "tripwire:dlp"


def test_one_reply_per_thread_per_run(env):
    cfg, clock, _, policy = env
    item = _item(cfg)
    run = RunState("r1")
    run.sent_per_thread[item.thread] = 1
    action, _ = resolve(act(type="mail.reply", to="@sender", template="clarify"), item, cfg, clock, "r1")
    assert policy.check(action, item, run).rule == "rate_limit_thread"


def test_hold_outside_working_hours_is_denied(env):
    cfg, clock, _, policy = env
    item = _item(cfg)
    tz = ZoneInfo(cfg.timezone)
    late = datetime(2026, 12, 2, 22, 0, tzinfo=tz)
    item.slots["slot#2"] = Slot("slot#2", late, late + timedelta(minutes=30), "FREE")
    action, _ = resolve(act(type="calendar.hold", slot="slot#2"), item, cfg, clock, "r1")
    v = policy.check(action, item, RunState("r1"))
    assert v.decision == "deny" and "OUTSIDE_HOURS" in v.reason


def test_risk_budget_asks_a_human_when_exhausted(env):
    cfg, clock, _, policy = env
    item = _item(cfg)
    run = RunState("r1")
    run.risk_spent = policy.risk_budget
    action, _ = resolve(act(type="calendar.hold", slot="slot#1"), item, cfg, clock, "r1")
    v = policy.check(action, item, run)
    assert v.decision == "approve" and v.rule == "risk_budget"


def test_kill_switch_denies_everything(env):
    cfg, clock, ks, policy = env
    ks.engage("test")
    item = _item(cfg)
    action, _ = resolve(act(type="mail.label", label="FYI"), item, cfg, clock, "r1")
    assert policy.check(action, item, RunState("r1")).rule == "kill_switch"


def test_a_long_note_to_the_owner_is_allowed_and_cut_to_fit_but_a_long_reply_is_refused(env):
    """A five-message digest once grew past the reply size limit and was refused, so the
    owner got no digest. Notes to the owner have their own, larger limit and are cut to fit."""
    cfg, clock, _, policy = env
    item = _item(cfg)
    note, _ = resolve(act(type="notify.owner", note="Needs a look."), item, cfg, clock, "r1")
    note.args["body"] += "x" * 4000  # longer than any reply may be
    assert policy.check(note, item, RunState("r1")).decision == "allow"
    reply, _ = resolve(act(type="mail.reply", to="@sender", template="clarify"), item, cfg, clock, "r1")
    reply.args["body"] += "x" * 4000
    assert policy.check(reply, item, RunState("r1")).rule == "size"
    subject, body = "[Leash] Digest: 40 handled, 40 need you", "one line of findings\n" * 3000
    cut = fit_for_owner(cfg, subject, body)
    assert len(subject) + 1 + len(cut) <= cfg.pol("mail.send.max_owner_body_chars")
    assert cut.endswith("Every detail is in the run's trace.]")
