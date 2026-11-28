"""Code checks the sender's weekday against the date, whatever the model noticed."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from leash.agent.context import ItemCtx, build_planner_view, resolve
from leash.agent.dates import check_dates
from leash.agent.reader import to_brief
from leash.clock import Clock
from leash.demo import demo_messages
from leash.safety.firewall import inspect_message
from leash.scheduling import Scheduler

TODAY = date(2026, 11, 29)  # a Sunday; 2 December 2026 is a Wednesday


def test_wrong_weekday_is_caught():
    [c] = check_dates("Shall we catch up on Thursday 02 December at 16:00 IST?", TODAY)
    assert c.when == date(2026, 12, 2)
    assert c.problem == 'You wrote "Thursday 02 December", but 02 December 2026 is a Wednesday.'
    assert date(2026, 12, 3) in c.near()  # a reader may have taken the Thursday instead


def test_right_weekdays_in_many_formats_pass():
    text = ("Wednesday 2 December works, or Thu, Dec 3rd, or Friday the 4th of December 2026, "
            "or 7 December (Monday), or Tuesday 2026-12-08.")
    assert check_dates(text, TODAY) == []


def test_impossible_date_and_year_rollover():
    [c] = check_dates("How about Monday 31 November?", TODAY)
    assert c.when is None and "does not exist" in c.problem
    # In late December, "Friday 1 January" means next year, when it really is a Friday.
    assert check_dates("Friday 1 January?", date(2026, 12, 28)) == []


def test_quoted_text_is_not_checked_again():
    reply = ("Sorry, I meant Wednesday 02 December.\n\nOn Sun, 29 Nov 2026 at 10:00, Leash wrote:\n"
             '> You wrote "Thursday 02 December", but 02 December 2026 is a Wednesday.')
    assert check_dates(reply, TODAY) == []


def test_model_misses_it_but_code_refuses_to_book_and_asks(cfg):
    """The exact miss from our first real run: the model read the date and reported no ambiguity."""
    clock = Clock(cfg.timezone, datetime(2026, 11, 29, 10, 0, tzinfo=ZoneInfo(cfg.timezone)))
    dana = demo_messages(cfg, clock)[2]
    ins = inspect_message(dana.as_bytes(), "k1", contacts=cfg.contacts, owner_email=cfg.owner_email)
    model_said = {"category": "meeting_request", "summary": "Dana wants to catch up.", "confidence": 0.95,
                  "meeting": {"is_request": True, "topic": "Partnership catch-up", "duration_minutes": 45,
                              "proposed_times": [{"start_local": "2026-12-02T16:00", "timezone": "Asia/Kolkata",
                                                  "text": "Thursday 02 December at 16:00 IST"}],
                              "flexible": False, "location": ""},
                  "instructions_to_ai": [], "requests_outside_scope": [], "pressure_tactics": [],
                  "conflicts_or_ambiguities": [], "data_quality_issues": []}
    brief = to_brief(model_said, cfg, clock, ins, "test")
    assert brief.date_checks and "is a Wednesday" in brief.ambiguities[0]
    item = ItemCtx(key="k1", ins=ins, brief=brief, trust="clean", thread="t1", auto_submitted=False)
    view = build_planner_view(cfg, clock, item, Scheduler(cfg, clock))
    assert view["proposed"][0]["status"] == "AMBIGUOUS"
    hold, why = resolve({"type": "calendar.hold", "slot": "proposed#1"}, item, cfg, clock, "r1")
    assert hold is None and "ambiguous" in why
    confirm, why = resolve({"type": "mail.reply", "to": "@sender", "template": "confirm", "slot": "proposed#1"},
                           item, cfg, clock, "r1")
    assert confirm is None and "ambiguous" in why
    ask, _ = resolve({"type": "mail.reply", "to": "@sender", "template": "clarify"}, item, cfg, clock, "r1")
    assert 'You wrote "Thursday 02 December", but 02 December 2026 is a Wednesday.' in ask.args["body"]
