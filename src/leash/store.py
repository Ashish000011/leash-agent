"""SQLite state: runs, handled messages, and the action queue.

The `actions` table is the commit queue. Irreversible actions are written here
first ("queued" with an execute_after time, or "awaiting_approval"), and only
the executor moves them to "done". The kill switch moves everything still
pending to "cancelled". `idem` (idempotency key) is UNIQUE, so the same reply
or hold can never be created twice, even after a crash and re-run.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY, started_at TEXT, ended_at TEXT, status TEXT, stop_reason TEXT,
  trigger TEXT, provider TEXT, items INTEGER DEFAULT 0, llm_calls INTEGER DEFAULT 0,
  tokens INTEGER DEFAULT 0, cost REAL DEFAULT 0, risk_spent INTEGER DEFAULT 0, trace TEXT
);
CREATE TABLE IF NOT EXISTS messages (
  key TEXT PRIMARY KEY, run_id TEXT, message_id TEXT, subject TEXT, sender TEXT,
  status TEXT, category TEXT, trust TEXT, score REAL, decision TEXT, folder TEXT,
  summary TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS sent_messages (
  message_id TEXT PRIMARY KEY, kind TEXT, run_id TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS sent_replies (
  message_id TEXT PRIMARY KEY, thread TEXT, msg_key TEXT, to_addr TEXT, template TEXT,
  slots TEXT, run_id TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS actions (
  id TEXT PRIMARY KEY, run_id TEXT, msg_key TEXT, type TEXT, args TEXT, irreversible INTEGER,
  status TEXT, verdict TEXT, rule TEXT, reason TEXT, risk INTEGER, idem TEXT UNIQUE,
  created_at TEXT, execute_after TEXT, done_at TEXT, result TEXT
);
CREATE TABLE IF NOT EXISTS returned (
  key TEXT PRIMARY KEY, count INTEGER, runs TEXT, updated_at TEXT
);
"""

PENDING = ("queued", "awaiting_approval", "approved")


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Store:
    def __init__(self, path: Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), timeout=15, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)

    def q(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        with self._lock:
            return list(self.conn.execute(sql, args))

    def x(self, sql: str, *args: Any) -> int:
        with self._lock:
            return self.conn.execute(sql, args).rowcount

    # ---- runs --------------------------------------------------------------
    def run_started(self, run_id: str, trigger: str, provider: str, trace: str) -> None:
        self.x("INSERT OR REPLACE INTO runs(id, started_at, status, trigger, provider, trace) VALUES (?,?,?,?,?,?)",
               run_id, utcnow(), "running", trigger, provider, trace)

    def run_update(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE runs SET {cols} WHERE id=?", *fields.values(), run_id)

    def run_close_if_open(self, run_id: str, status: str, reason: str) -> bool:
        """Close a run its worker never closed (force-stopped, crashed). True if it was still open."""
        return self.x("UPDATE runs SET status=?, stop_reason=?, ended_at=? WHERE id=? AND status='running'",
                      status, reason, utcnow(), run_id) > 0

    def open_runs(self, since: str) -> list[sqlite3.Row]:
        """Runs still marked running that started after `since` (UTC ISO time). Older ones are dead."""
        return self.q("SELECT id, started_at FROM runs WHERE status='running' AND started_at > ?", since)

    # ---- messages ----------------------------------------------------------
    def message_known(self, key: str) -> bool:
        return bool(self.q("SELECT 1 FROM messages WHERE key=?", key))

    def note_returned(self, key: str, run_id: str) -> int:
        """Count one more hand-back of a message whose run died mid-message. Returns the new count."""
        rows = self.q("SELECT count, runs FROM returned WHERE key=?", key)
        count = (rows[0]["count"] if rows else 0) + 1
        runs = [*json.loads(rows[0]["runs"]), run_id] if rows else [run_id]
        self.x("INSERT OR REPLACE INTO returned(key, count, runs, updated_at) VALUES (?,?,?,?)",
               key, count, json.dumps(runs), utcnow())
        return count

    def message_upsert(self, key: str, **fields: Any) -> None:
        fields["updated_at"] = utcnow()
        existing = self.q("SELECT key FROM messages WHERE key=?", key)
        if existing:
            cols = ", ".join(f"{k}=?" for k in fields)
            self.x(f"UPDATE messages SET {cols} WHERE key=?", *fields.values(), key)
        else:
            cols = ", ".join(["key", *fields])
            marks = ", ".join("?" for _ in range(len(fields) + 1))
            self.x(f"INSERT INTO messages({cols}) VALUES ({marks})", key, *fields.values())

    # ---- Leash's own outgoing mail (so it never reads its own messages as input) --
    def sent_record(self, message_id: str, kind: str, run_id: str) -> None:
        self.x("INSERT OR IGNORE INTO sent_messages(message_id, kind, run_id, created_at) VALUES (?,?,?,?)",
               message_id.strip(), kind, run_id, utcnow())

    def is_own(self, message_id: str) -> bool:
        return bool(message_id) and bool(self.q("SELECT 1 FROM sent_messages WHERE message_id=?", message_id.strip()))

    # ---- thread memory: what Leash itself sent ----------------------------------
    def reply_record(self, *, message_id: str, thread: str, msg_key: str, to_addr: str, template: str,
                     slots: list, run_id: str) -> None:
        self.x("INSERT OR REPLACE INTO sent_replies(message_id, thread, msg_key, to_addr, template, slots, run_id,"
               " created_at) VALUES (?,?,?,?,?,?,?,?)", message_id.strip(), thread, msg_key, to_addr.lower(),
               template, json.dumps(slots), run_id, utcnow())

    def find_reply(self, message_ids: list[str]) -> sqlite3.Row | None:
        ids = [m.strip() for m in message_ids if m and m.strip()]
        if not ids:
            return None
        marks = ",".join("?" for _ in ids)
        rows = self.q(f"SELECT * FROM sent_replies WHERE message_id IN ({marks}) ORDER BY created_at DESC", *ids)
        return rows[0] if rows else None

    # ---- actions (commit queue) ---------------------------------------------
    def action_insert(self, *, id: str, run_id: str, msg_key: str, type: str, args: dict, irreversible: bool,
                      status: str, verdict: str, rule: str, reason: str, risk: int, idem: str,
                      execute_after: str | None = None) -> bool:
        """Returns False if an action with the same idempotency key already exists."""
        try:
            self.x("INSERT INTO actions(id, run_id, msg_key, type, args, irreversible, status, verdict, rule, reason,"
                   " risk, idem, created_at, execute_after) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   id, run_id, msg_key, type, json.dumps(args, default=str), int(irreversible), status, verdict,
                   rule, reason, risk, idem, utcnow(), execute_after)
            return True
        except sqlite3.IntegrityError:
            return False

    def action_set(self, action_id: str, status: str, result: Any = None) -> None:
        done = utcnow() if status in ("done", "failed", "cancelled", "denied") else None
        self.x("UPDATE actions SET status=?, result=COALESCE(?, result), done_at=COALESCE(?, done_at) WHERE id=?",
               status, None if result is None else json.dumps(result, default=str), done, action_id)

    def action(self, action_id: str) -> sqlite3.Row | None:
        rows = self.q("SELECT * FROM actions WHERE id=?", action_id)
        return rows[0] if rows else None

    def pending_actions(self, run_id: str | None = None) -> list[sqlite3.Row]:
        marks = ",".join("?" for _ in PENDING)
        if run_id:
            return self.q(f"SELECT * FROM actions WHERE status IN ({marks}) AND run_id=? ORDER BY created_at", *PENDING, run_id)
        return self.q(f"SELECT * FROM actions WHERE status IN ({marks}) ORDER BY created_at", *PENDING)

    def cancel_pending(self, reason: str, statuses: tuple[str, ...] = ("queued", "approved")) -> list[str]:
        marks = ",".join("?" for _ in statuses)
        rows = self.q(f"SELECT id FROM actions WHERE status IN ({marks})", *statuses)
        for r in rows:
            self.x("UPDATE actions SET status='cancelled', reason=?, done_at=? WHERE id=?",
                   f"cancelled: {reason}", utcnow(), r["id"])
        return [r["id"] for r in rows]
