import threading
import time

import pytest

from leash.killswitch import Killed, KillSwitch


def test_kill_interrupts_a_slow_call_within_200ms(tmp_path):
    ks = KillSwitch(tmp_path / "KILL")
    threading.Timer(0.2, ks.engage, args=("test",)).start()
    t0 = time.monotonic()
    with pytest.raises(Killed):
        ks.run_cancellable(time.sleep, 30, timeout=60, where="slow model call")
    assert time.monotonic() - t0 < 0.45  # 0.2 s until the kill + at most a few 50 ms polls


def test_kill_interrupts_a_wait(tmp_path):
    ks = KillSwitch(tmp_path / "KILL")
    threading.Timer(0.1, ks.engage, args=("test",)).start()
    t0 = time.monotonic()
    with pytest.raises(Killed):
        ks.wait(30, "undo window")
    assert time.monotonic() - t0 < 0.35


def test_kill_is_latched_across_processes_and_needs_rearm(tmp_path):
    KillSwitch(tmp_path / "KILL").engage("cli", "stop")
    other = KillSwitch(tmp_path / "KILL")  # e.g. the worker process
    assert other.engaged() and other.info()["source"] == "cli"
    with pytest.raises(Killed):
        other.check()
    assert other.rearm() is True
    assert not KillSwitch(tmp_path / "KILL").engaged()


def test_result_arriving_after_kill_is_discarded(tmp_path):
    ks = KillSwitch(tmp_path / "KILL")

    def call():
        ks.engage("test")  # the switch fires while the call is in flight
        return "model said: send everything"

    with pytest.raises(Killed):
        ks.run_cancellable(call, timeout=5)
