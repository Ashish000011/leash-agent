"""The demo waves and the CLI's short run ids (no sandbox, no model)."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from leash.cli import _trace_path
from leash.clock import Clock
from leash.demo import demo_messages, wave2_messages


def test_wave_two_is_three_new_requests_from_known_contacts(cfg):
    clock = Clock(cfg.timezone, datetime(2026, 11, 29, 10, 0, tzinfo=ZoneInfo(cfg.timezone)))
    wave1, wave2 = demo_messages(cfg, clock), wave2_messages(cfg, clock)
    assert len(wave2) == 3
    # Every message is new, so the idempotency keys never swallow wave 2 as a repeat.
    assert len({m["Message-ID"] for m in wave1 + wave2}) == 8
    contacts = {c["email"] for c in cfg.contacts}
    assert {m["From"].addresses[0].addr_spec for m in wave2} <= contacts
    for m in wave2:  # each one names a weekday date and a time inside working hours
        body = m.get_content()
        assert " IST" in body and not any(day in body for day in ("Saturday", "Sunday"))


def test_a_short_run_id_finds_its_trace(cfg):
    for rid in ("r20261129-101500-zz01", "r20261129-101900-zz02"):
        d = cfg.paths.runs / rid
        d.mkdir(parents=True)
        (d / "trace.jsonl").write_text("{}\n")
    assert _trace_path(cfg, "zz01") == cfg.paths.runs / "r20261129-101500-zz01" / "trace.jsonl"
    with pytest.raises(SystemExit, match="matches 2 runs"):
        _trace_path(cfg, "zz0")
    with pytest.raises(SystemExit, match="no trace found"):
        _trace_path(cfg, "zzzz")
