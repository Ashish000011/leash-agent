"""Replay a recorded run: answer each model call with the response stored in
the original trace (in order, per purpose). No network, no key, $0.

`leash replay` uses this to re-run the agent on the same inputs and check that
the code makes the same decisions, which is the strongest form of "a human can
reconstruct and replay what happened".
"""
from __future__ import annotations

from collections import defaultdict, deque
from pathlib import Path

from ..audit import AuditLog, iter_records
from .base import LLMResult, LLMUnavailable, Meter, parse_json
from .openai_compat import messages_sha


class ReplayLLM:
    provider = "replay"

    def __init__(self, trace: Path, audit: AuditLog, meter: Meter):
        self.audit = audit
        self.meter = meter
        self.queue: dict[str, deque] = defaultdict(deque)
        self.request_sha: dict[int, str] = {}
        self.mismatches = 0
        self.guard: deque = deque()
        for rec in iter_records(Path(trace)):
            if rec["type"] == "llm.request":
                self.request_sha[rec["seq"]] = rec["data"].get("messages_sha", "")
            if rec["type"] == "llm.response" and rec["data"].get("valid", True):
                d = rec["data"]
                self.queue[rec["step"]].append((d, self.request_sha.get(d.get("request_seq"), "")))
            if rec["type"] == "promptguard.score":
                self.guard.append(rec["data"].get("score"))

    def chat(self, purpose: str, messages: list[dict], schema: dict | None = None, schema_name: str = "output",
             max_tokens: int = 1500) -> LLMResult:
        if not self.queue[purpose]:
            raise LLMUnavailable(f"replay: no recorded {purpose} response left")
        d, sha = self.queue[purpose].popleft()
        now_sha = messages_sha(messages)
        same = (sha == now_sha)
        if not same:
            self.mismatches += 1
        req = self.audit.write("llm.request", purpose, provider="replay", model=d.get("model"), messages=messages,
                               messages_sha=now_sha, schema=schema_name if schema else None, replay_prompt_matches=same)
        parsed = None
        if schema is not None:
            parsed, errors = parse_json(d["content"], schema)
            if errors:
                raise LLMUnavailable(f"replay: recorded response no longer matches schema: {errors[:2]}")
        self.meter.add(0, 0, 0.0)
        self.audit.write("llm.response", purpose, provider="replay", model=d.get("model"), request_seq=req["seq"],
                         content=d["content"], valid=True, prompt_tokens=0, completion_tokens=0, latency_ms=0,
                         cost_usd_if_paid=0.0, meter=self.meter.snapshot())
        return LLMResult(d["content"], parsed, d.get("model", "replay"), "replay")

    def prompt_guard(self, text: str) -> float | None:
        return self.guard.popleft() if self.guard else None
