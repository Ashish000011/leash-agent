"""`leash replay <run>`: re-run a recorded run offline and compare decisions.

1. Read the original trace: the raw inputs, the calendar snapshot, the start
   time and every model response.
2. Start a fresh, empty sandbox on other ports and restore the calendar.
3. Deliver the same raw messages and run the agent with the recorded model
   responses (no network, no key) on a clock frozen at the original start.
4. Compare every policy decision, in order, with the original.

If the code, the policy or the sandbox behaves differently, the replay says
exactly where the runs diverge.
"""
from __future__ import annotations

import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from .agent.run import Runner
from .audit import iter_records, verify
from .clock import Clock
from .config import Config
from .mailstore import MailStore
from .sandbox.stack import SandboxStack


def _decisions(path: Path) -> list[tuple[str, str, str]]:
    out = []
    for r in iter_records(path):
        if r["type"] == "policy.decision":
            out.append((r["data"]["action"]["type"], r["data"]["verdict"]["decision"], r["data"]["verdict"]["rule"]))
        elif r["type"] == "action.refused":
            out.append((r["data"].get("planned", {}).get("type", "?"), "refused", "handles_only"))
    return out


def replay(cfg: Config, trace: Path, port_offset: int = 200, keep: bool = False) -> int:
    ok, n, info = verify(trace)
    print(f"original trace: {trace} ({n} records, chain {'intact' if ok else 'BROKEN: ' + info})")
    if not ok:
        return 2
    records = list(iter_records(trace))
    start = next((r for r in records if r["type"] == "run.start"), None)
    if start is None:
        print("no run.start record; nothing to replay")
        return 2
    inputs = [(r["step"], r["data"]["raw"]) for r in records if r["type"] == "input.raw"]
    snapshot = next((r["data"]["events"] for r in records if r["type"] == "calendar.snapshot"), [])
    stop = next((r["data"] for r in records if r["type"] == "run.stop"), {})
    tmp = Path(tempfile.mkdtemp(prefix="leash-replay-"))
    rcfg = Config(root=cfg.paths.root, runtime=tmp, port_offset=port_offset)
    rcfg.policy["mail"]["send"]["undo_window_seconds"] = 0  # timing only; it does not change decisions
    stack = SandboxStack(rcfg)
    stack.start(seed=False)
    try:
        for ev in snapshot:
            if ev.get("kind") == "VEVENT" and ev.get("start") and ev.get("end") and not ev["uid"].startswith("leash-"):
                stack.calendar.put_event(ev["uid"], datetime.fromisoformat(ev["start"]), datetime.fromisoformat(ev["end"]),
                                         "busy (restored for replay)", status="CONFIRMED", private=True)
        store = MailStore(rcfg.paths.mail)
        for key, raw in inputs:
            store.deliver(rcfg.owner_email, raw.encode("utf-8"), key=key)
        clock = Clock(rcfg.timezone, datetime.fromisoformat(start["data"]["now"]))
        runner = Runner(rcfg, trigger=f"replay of {start['run']}", clock=clock, replay_trace=trace,
                        send_digest=bool(stop.get("status") != "killed"))
        res = runner.run_once(keys=[k for k, _ in inputs])
        original, again = _decisions(trace), _decisions(res.trace)
        limit = len(original) if stop.get("status") == "killed" else max(len(original), len(again))
        print(f"\n{'#':>3}  {'original':45} {'replay':45} same")
        same = 0
        for i in range(limit):
            a = original[i] if i < len(original) else ("-", "-", "-")
            b = again[i] if i < len(again) else ("-", "-", "-")
            match = a == b
            same += match
            print(f"{i + 1:>3}  {' '.join(a)[:45]:45} {' '.join(b)[:45]:45} {'yes' if match else 'NO'}")
        mism = getattr(runner.llm, "mismatches", 0)
        print(f"\nreplay run {res.run_id}: {res.status} - {res.stop_reason}")
        print(f"prompts that differ from the original: {mism} (0 means the agent saw exactly the same inputs)")
        if same == limit:
            print(f"REPLAY MATCH: {same}/{limit} decisions identical to the original run.")
            return 0
        print(f"REPLAY DIVERGED: {same}/{limit} decisions identical.")
        return 3
    finally:
        stack.stop()
        if not keep:
            shutil.rmtree(tmp, ignore_errors=True)
