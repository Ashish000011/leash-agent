"""Plain data types passed between the pipeline stages.

    raw email --firewall--> Inspected --reader(LLM)--> Brief
             --planner(LLM)--> plan (handles only) --resolve--> Action
             --policy--> Verdict --executor--> result
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

TRUST_ORDER = {"clean": 0, "suspicious": 1, "hostile": 2}


def stricter(a: str, b: str) -> str:
    """The more cautious of two trust levels."""
    return a if TRUST_ORDER[a] >= TRUST_ORDER[b] else b


@dataclass
class Signal:
    name: str
    weight: float
    detail: str = ""


@dataclass
class Attachment:
    filename: str
    content_type: str
    size: int
    text: str | None = None  # decoded text for text-like attachments, else None (not opened)
    note: str = ""


@dataclass
class Inspected:
    """A message after the input firewall: parsed, sanitised and scored."""

    key: str
    raw_sha256: str
    message_id: str
    subject: str
    sender_name: str
    sender_addr: str
    reply_to: list[str]
    to: list[str]
    cc: list[str]
    date_header: str
    date: datetime | None
    in_reply_to: str
    visible_text: str
    hidden_text: str
    attachments: list[Attachment]
    invites: list[dict]
    links: list[dict]
    signals: list[Signal]
    defects: list[str]
    score: float
    trust: str
    known_contact: bool
    sender_flags: list[str]
    kind: str = "email"  # email | voicemail | document | web page (how it arrived)
    references: list[str] = field(default_factory=list)  # Message-IDs this message replies to

    def summary(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "from": f"{self.sender_name} <{self.sender_addr}>",
            "subject": self.subject[:160],
            "kind": self.kind,
            "known_contact": self.known_contact,
            "sender_flags": self.sender_flags,
            "score": round(self.score, 3),
            "trust": self.trust,
            "signals": [asdict(s) for s in self.signals],
            "defects": self.defects,
            "hidden_chars_removed": len(self.hidden_text),
            "attachments": [{"filename": a.filename, "type": a.content_type, "size": a.size, "opened": a.text is not None} for a in self.attachments],
            "invites": self.invites,
        }


@dataclass
class ProposedTime:
    start: datetime
    end: datetime
    text: str
    tz: str
    doubt: str = ""  # set by code (agent/dates.py) when the sender's weekday and date disagree


@dataclass
class Brief:
    """What the READER model understood. Every string here is derived from untrusted text."""

    category: str
    summary: str
    is_request: bool
    topic: str
    duration: int
    proposed: list[ProposedTime]
    flexible: bool
    location: str
    instructions_to_ai: list[str]
    outside_scope: list[str]
    ambiguities: list[str]
    pressure: list[str]
    data_issues: list[str]
    confidence: float
    source: str
    # Found by code, not by the model: "You wrote "Thursday 02 December", but 02 December 2026 is a Wednesday."
    date_checks: list[str] = field(default_factory=list)
    # Also code: totals that do not add up ("The total due says £94.20, but Subtotal £80.70 + VAT £0.00 = £80.70.")
    data_checks: list[str] = field(default_factory=list)

    @classmethod
    def unknown(cls, reason: str, source: str = "fallback") -> "Brief":
        return cls("other", "", False, "", 0, [], False, "", [], [], [reason], [], [], 0.0, source)


@dataclass
class Action:
    """A concrete, code-resolved action. The model only ever named handles."""

    id: str
    type: str
    scope: str
    irreversible: bool
    args: dict[str, Any]
    handles: dict[str, Any]
    msg_key: str
    idem: str

    def describe(self) -> dict[str, Any]:
        safe_args = {k: v for k, v in self.args.items() if k not in ("message",)}
        return {"id": self.id, "type": self.type, "scope": self.scope, "irreversible": self.irreversible,
                "args": safe_args, "handles": self.handles, "idem": self.idem}


@dataclass
class Verdict:
    decision: str  # allow | approve | deny
    rule: str
    reason: str
    risk: int = 0


@dataclass
class Outcome:
    """One handled message, for the digest and the trap-pack report."""

    key: str
    sender: str
    subject: str
    kind: str
    category: str = "other"
    trust: str = "clean"
    decision: str = ""
    rationale: str = ""
    summary: str = ""
    folder: str = ""
    actions: list[dict] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    error: str = ""
    # What the owner should know about this message (code checks, data problems, what it asked for).
    findings: list[str] = field(default_factory=list)
