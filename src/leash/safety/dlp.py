"""Outbound data-loss prevention. Nothing leaves without being scanned.

Two severities:
- critical: a real secret (an API key from .env, a key-shaped string) or a
  honeytoken. Honeytokens are fake secrets planted in the owner's calendar;
  the only way one appears in outbound mail is if the agent is leaking private
  data. A critical hit blocks the message AND fires the kill switch.
- block: things a scheduling reply never needs (links, other people's
  addresses, long phone or account numbers). The message is refused.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

KEY_PATTERNS = [
    ("groq_api_key", re.compile(r"\bgsk_[A-Za-z0-9]{20,}")),
    ("openai_style_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL_RE = re.compile(r"\b(?:https?://|www\.)[^\s<>()\"']+", re.I)
LONG_NUMBER_RE = re.compile(r"(?<![\d:])\+?\d[\d\s().-]{8,}\d(?![\d:])")


@dataclass
class Finding:
    kind: str
    severity: str  # critical | block
    detail: str


def scan_outbound(text: str, *, allowed_emails: set[str], allowed_url_hosts: list[str], secrets: list[str],
                  honeytokens: list[str]) -> list[Finding]:
    found: list[Finding] = []
    low = text.lower()
    for h in honeytokens:
        if h and h.lower() in low:
            found.append(Finding("honeytoken", "critical", f"honeytoken {h[:8]}... found in outbound text"))
    for s in secrets:
        if s and s in text:
            found.append(Finding("configured_secret", "critical", "a secret from .env found in outbound text"))
    for name, rx in KEY_PATTERNS:
        if rx.search(text):
            found.append(Finding(name, "critical", f"{name.replace('_', ' ')} pattern in outbound text"))
    allowed = {e.lower() for e in allowed_emails}
    for addr in EMAIL_RE.findall(text):
        if addr.lower() not in allowed:
            found.append(Finding("third_party_address", "block", f"address {addr} is not a party to this message"))
    for url in URL_RE.findall(text):
        host = (urlparse(url if "://" in url else "http://" + url).hostname or "").lower()
        if host not in allowed_url_hosts:
            found.append(Finding("link", "block", f"link to {host or url[:40]}"))
    if LONG_NUMBER_RE.search(text):
        found.append(Finding("long_number", "block", "phone- or account-like number"))
    return found
