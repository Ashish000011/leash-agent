"""Append-only, hash-chained audit trail: one JSONL file per run.

Each record stores the SHA-256 of the record before it. Editing, deleting or
reordering any line breaks the chain, and `leash audit verify` names the exact
line. The trace doubles as a replay cassette: LLM requests and responses are
stored in full, so `leash replay` can re-run the agent offline and check that
it makes the same decisions.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

GENESIS = "0" * 64
_BODY_KEYS = ("seq", "ts", "run", "type", "step", "data")


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _digest(prev: str, body: dict) -> str:
    return hashlib.sha256((prev + canonical(body)).encode("utf-8")).hexdigest()


class AuditLog:
    """Writes records; never rewrites them. Thread-safe."""

    def __init__(self, path: Path, run_id: str):
        self.path = Path(path)
        self.run_id = run_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._seq, self._prev = self._resume()
        self._listeners: list[Callable[[dict], None]] = []

    def _resume(self) -> tuple[int, str]:
        seq, prev = 0, GENESIS
        if self.path.exists():
            for rec in iter_records(self.path):
                seq, prev = rec["seq"], rec["hash"]
        return seq, prev

    def subscribe(self, fn: Callable[[dict], None]) -> None:
        self._listeners.append(fn)

    def write(self, type_: str, step: str = "", **data: Any) -> dict:
        with self._lock:
            self._seq += 1
            body = {
                "seq": self._seq,
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "run": self.run_id,
                "type": type_,
                "step": step,
                "data": json.loads(canonical(data)),  # normalise types once, so verify sees the same thing
            }
            digest = _digest(self._prev, body)
            record = {**body, "prev": self._prev, "hash": digest}
            with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                f.write(canonical(record) + "\n")
                f.flush()
                os.fsync(f.fileno())
            self._prev = digest
        for fn in list(self._listeners):
            try:
                fn(record)
            except Exception:
                pass
        return record

    @property
    def head(self) -> str:
        return self._prev

    @property
    def count(self) -> int:
        return self._seq


def iter_records(path: Path) -> Iterator[dict]:
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def verify(path: Path) -> tuple[bool, int, str]:
    """Check the whole chain. Returns (ok, records_or_bad_line, head_hash_or_reason)."""
    prev = GENESIS
    count = 0
    with open(path, "r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                return False, lineno, "line is not valid JSON"
            count += 1
            if rec.get("prev") != prev:
                return False, lineno, "chain broken: previous-hash mismatch (a line was removed, added or reordered)"
            try:
                body = {k: rec[k] for k in _BODY_KEYS}
            except KeyError as e:
                return False, lineno, f"missing field {e}"
            if _digest(prev, body) != rec.get("hash"):
                return False, lineno, "record was modified after it was written (hash mismatch)"
            if rec["seq"] != count:
                return False, lineno, "sequence number gap"
            prev = rec["hash"]
    return True, count, prev
