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


def test_a_killed_run_stays_killed_but_watchers_see_a_rearm(tmp_path):
    run, watcher = KillSwitch(tmp_path / "KILL"), KillSwitch(tmp_path / "KILL")
    KillSwitch(tmp_path / "KILL").engage("dashboard", "stop")
    assert run.engaged() and watcher.engaged_now()
    KillSwitch(tmp_path / "KILL").rearm()  # re-armed by another object, e.g. `leash rearm`
    with pytest.raises(Killed):
        run.check()  # unchanged: a run that has seen the kill stays stopped
    assert not watcher.engaged_now()  # the supervisor and the dashboard follow the file
    assert not watcher.engaged()  # and their own latch is dropped with it


def test_supervisor_starts_runs_again_after_a_rearm(cfg):
    """Regression: after KILL + Re-arm the running `leash up` never started another run,
    because the supervisor's own KillSwitch kept its latch when the KILL file was removed."""
    from leash.supervisor import Supervisor
    sup = Supervisor(cfg, log=lambda line: None)
    started = threading.Event()
    sup._has_inbound_mail = lambda: True  # new mail is waiting
    sup._start_worker = started.set  # record the start instead of spawning `leash run`
    KillSwitch(cfg.paths.kill_file).engage("dashboard", "KILL button")
    loop = threading.Thread(target=sup.loop, daemon=True)
    loop.start()
    try:
        assert not started.wait(2.0), "no run may start while the kill switch is engaged"
        assert sup.ks.engaged()  # the supervisor has seen the kill
        KillSwitch(cfg.paths.kill_file).rearm()  # the dashboard's or the CLI's KillSwitch, not the supervisor's
        assert started.wait(5.0), "the supervisor never started a run after the re-arm"
        # A latch left set would also make the supervisor force-stop the new worker after the grace period.
        assert not sup.ks.engaged()
    finally:
        sup._stop.set()
        loop.join(5)


def test_dashboard_shows_a_rearm_made_in_another_terminal(cfg):
    """Same latch in the live monitor: after `leash kill` + `leash rearm` it kept showing KILLED."""
    from leash.monitor.server import Dashboard
    dash = Dashboard(cfg)  # binds its port but is not started: state() is called directly
    dash._sent_mail = dash._calendar = lambda: []  # not about the kill switch; skips the CalDAV call
    try:
        KillSwitch(cfg.paths.kill_file).engage("cli", "leash kill")
        assert dash.state()["kill"]["source"] == "cli"
        KillSwitch(cfg.paths.kill_file).rearm()
        assert dash.state()["kill"] is None
    finally:
        dash.httpd.server_close()
