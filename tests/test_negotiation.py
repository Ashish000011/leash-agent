"""A full negotiation across two unattended runs, with a sandbox persona."""
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path

from leash.agent.run import Runner
from leash.audit import iter_records
from leash.clock import Clock
from leash.config import Config
from leash.demo import demo_messages
from leash.mailstore import MailStore
from leash.sandbox.feeder import deliver_raw
from leash.sandbox.stack import SandboxStack

ROOT = Path(__file__).resolve().parents[1]


def test_offer_then_persona_picks_option_two_then_booked():
    tmp = Path(tempfile.mkdtemp(prefix="leash-nego-"))
    c = Config(root=ROOT, runtime=tmp, port_offset=800)
    c.policy["mail"]["send"]["undo_window_seconds"] = 0
    c.world["personas"][0]["delay_seconds"] = 0.3
    stack = SandboxStack(c, personas=True)
    stack.start()
    try:
        arjun = demo_messages(c, Clock(c.timezone))[1]  # asks for a time that clashes
        deliver_raw(c, "arjun.mehta@example.org", arjun.as_bytes())
        first = Runner(c, trigger="test-1", send_digest=False).run_once()
        assert first.outcomes[0].decision == "propose_alternatives"
        offered = next(r["data"]["action"]["args"]["slot_times"] for r in iter_records(first.trace)
                       if r["type"] == "policy.decision" and r["data"]["action"]["type"] == "mail.reply")
        assert len(offered) >= 2

        store = MailStore(c.paths.mail)
        for _ in range(100):  # wait for "Arjun" to answer
            if store.list_new(c.owner_email):
                break
            time.sleep(0.1)
        assert store.list_new(c.owner_email), "persona did not answer"

        second = Runner(c, trigger="test-2", send_digest=False).run_once()
        recs = list(iter_records(second.trace))
        assert any(r["type"] == "thread.memory" for r in recs)
        assert second.outcomes[0].decision == "book"
        hold = next(r["data"] for r in recs if r["type"] == "policy.decision"
                    and r["data"]["action"]["type"] == "calendar.hold")
        assert hold["verdict"]["decision"] == "allow"
        assert datetime.fromisoformat(hold["action"]["args"]["start"]) == datetime.fromisoformat(offered[1][0])
        # the confirmation reached Arjun's sandbox mailbox
        assert len(store.all_messages("arjun.mehta@example.org")) == 2
    finally:
        stack.stop()
        shutil.rmtree(tmp, ignore_errors=True)
