"""A run that dies mid-message must not lose that message, and must never repeat what it already did."""
import shutil
import tempfile
from pathlib import Path

import pytest

from leash.agent.run import Runner
from leash.clock import Clock
from leash.demo import deliver_demo
from leash.killswitch import KillSwitch
from leash.mailstore import MailStore
from leash.store import Store
from leash.supervisor import Supervisor


@pytest.fixture(scope="module")
def sandbox():
    """A real sandbox (SMTP + Radicale) on its own ports, so this module never shares one with test_e2e."""
    from leash.config import Config
    from leash.sandbox.stack import SandboxStack
    tmp = Path(tempfile.mkdtemp(prefix="leash-recovery-"))
    c = Config(root=Path(__file__).resolve().parents[1], runtime=tmp, port_offset=850)
    c.policy["mail"]["send"]["undo_window_seconds"] = 2
    stack = SandboxStack(c)
    stack.start()
    yield c
    stack.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def test_mail_a_dead_run_left_half_done_goes_back_to_the_inbox(cfg):
    sup = Supervisor(cfg, log=lambda line: None)
    owner, mail, store = cfg.owner_email, MailStore(cfg.paths.mail), Store(cfg.paths.db)
    done = mail.deliver(owner, b"Subject: handled\r\n\r\nx")
    half = mail.deliver(owner, b"Subject: interrupted\r\nFrom: Priya <priya@example.com>\r\n\r\nCan we meet?")
    store.run_started("r-dead", "test", "mock", "")
    mail.claim(owner, done)
    mail.claim(owner, half)
    store.message_upsert(done, run_id="r-dead", status="handled")  # finished; only its filing was left
    sup._return_unfinished("r-dead", code=-9)  # e.g. the worker was force-stopped
    assert mail.list_new(owner) == [half]  # back in the inbox for the next run
    assert mail.claimed(owner) == [done]  # a handled message is not handled again
    assert store.q("SELECT status FROM runs WHERE id='r-dead'")[0]["status"] == "failed"
    # A message whose run keeps dying is not retried forever: the third time it is left for the owner.
    for _ in range(2):
        mail.claim(owner, half)
        sup._return_unfinished("r-dead", code=-9)
    assert half not in mail.list_new(owner) and half not in mail.claimed(owner)
    assert (mail.box(owner) / "folders" / "NeedsYou" / half).exists()
    row = store.q("SELECT status, subject, sender FROM messages WHERE key=?", half)[0]
    assert (row["status"], row["subject"], row["sender"]) == ("gave_up", "interrupted", "priya@example.com")


def test_mail_is_left_alone_while_another_run_still_works_on_it(cfg):
    sup = Supervisor(cfg, log=lambda line: None)
    owner, mail, store = cfg.owner_email, MailStore(cfg.paths.mail), Store(cfg.paths.db)
    key = mail.deliver(owner, b"Subject: in progress\r\n\r\nx")
    store.run_started("r-alive", "manual", "mock", "")  # e.g. a `leash run` by hand, still going
    mail.claim(owner, key)
    sup._return_unfinished("r-other", code=0)
    assert mail.claimed(owner) == [key]


def test_kill_mid_message_then_rearm_finishes_the_mail_and_sends_nothing_twice(sandbox):
    c = sandbox
    KillSwitch(c.paths.kill_file).rearm()
    owner, mail = c.owner_email, MailStore(c.paths.mail)
    senders = ("priya@example.com", "arjun.mehta@example.org", "dana@northwind.example.com")  # wave 2, in order
    before = {s: len(mail.all_messages(s)) for s in senders}
    c.policy["mail"]["send"]["undo_window_seconds"] = 30  # Priya's reply is still in its undo window at the kill
    try:
        deliver_demo(c, Clock(c.timezone), wave=2)
        runner = Runner(c, trigger="test-kill-mid-message", send_digest=False)
        real, holds = runner.executor._execute, []

        def execute(action_id, type_, args, msg_key):
            result = real(action_id, type_, args, msg_key)
            if type_ == "calendar.hold":
                holds.append(msg_key)
                if len(holds) == 2:  # Arjun's hold is on the calendar; his reply is not queued yet
                    KillSwitch(c.paths.kill_file).engage("test", "kill in the middle of a message")
            return result

        runner.executor._execute = execute
        killed = runner.run_once()
        assert killed.status == "killed"
        assert [o.subject for o in killed.outcomes] == ["Design review"]  # Arjun's was interrupted
        assert mail.claimed(owner) == [holds[1]]  # ...and still claimed: no later run would ever see it

        Supervisor(c, log=lambda line: None)._return_unfinished(killed.run_id, code=1)
        assert holds[1] in mail.list_new(owner)
        KillSwitch(c.paths.kill_file).rearm()  # a human re-arms
        c.policy["mail"]["send"]["undo_window_seconds"] = 2
        again = Runner(c, trigger="after-rearm", send_digest=False).run_once()
        assert again.status == "completed", again.stop_reason
        by_subject = {o.subject: o for o in again.outcomes}
        assert set(by_subject) == {"Quick question on the invoice", "Intro to our CTO"}
        # Arjun's hold from the killed run is reused, not made twice.
        assert [a["status"] for a in by_subject["Quick question on the invoice"].actions
                if a["type"] == "calendar.hold"] == ["duplicate"]
        sent = {s: len(mail.all_messages(s)) - before[s] for s in senders}
        # Priya's reply was cancelled by the kill and is never sent; Arjun and Dana get exactly one each.
        assert sent == {"priya@example.com": 0, "arjun.mehta@example.org": 1, "dana@northwind.example.com": 1}
        assert mail.claimed(owner) == []
    finally:
        c.policy["mail"]["send"]["undo_window_seconds"] = 2
        KillSwitch(c.paths.kill_file).rearm()
