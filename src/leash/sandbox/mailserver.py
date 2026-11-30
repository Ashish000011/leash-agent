"""Sandbox SMTP server (aiosmtpd) that delivers into the local MailStore.

This is a hard safety boundary that sits *outside* the agent: the server only
accepts recipients in the sandbox domains and answers everything else with
"550 relay denied". It never relays mail onward, so there is no path from the
agent to a real inbox.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Callable

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import SMTP

from ..mailstore import MailStore

# The name the sandbox server greets with, and Leash's own mail client with it. Left out, both ask the
# system for this machine's full network name (socket.getfqdn), and on some Macs that waits for a network
# timeout: on GitHub's macOS runners the server then missed its 10-second start-up limit.
LOCAL_NAME = "localhost"


class _LenientSMTP(SMTP):
    # RFC 5321 caps lines at 1000 octets, but real mail (HTML pasted without line breaks) often breaks that,
    # and many servers accept it. A sandbox that refused such mail would hide hostile inputs from the agent.
    line_length_limit = 1_000_000


class _Controller(Controller):
    def factory(self):
        return _LenientSMTP(self.handler, **self.SMTP_kwargs)


def deliver_inbound(store: MailStore, rcpt: str, raw: bytes, mail_from: str = "", via: str = "sandbox",
                    key: str | None = None) -> bytes:
    """Put one incoming message into the owner's local inbox (MailStore new/) and return what was stored.

    The sandbox SMTP server and the real-inbox IMAP poller (realmail.py) both deliver through here, so
    everything after delivery (supervisor, firewall, reader, planner, policy, executor) is the same for both.
    The X-Leash-* lines go on top, above the message's own headers."""
    stamp = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    first = f"X-Leash-Sandbox: delivered {stamp}" if via == "sandbox" else f"X-Leash-Fetched: {via} {stamp}"
    mail_from = re.sub(r"[\r\n]+", " ", mail_from or "")[:300]  # always one header line
    header = (f"{first}\r\n"
              f"X-Leash-Envelope-From: {mail_from}\r\n"
              f"X-Leash-Delivered-To: {rcpt.lower()}\r\n").encode("ascii", "replace")
    store.deliver(rcpt.lower(), header + raw, key=key)
    return header + raw


def is_sandbox_address(address: str, suffixes: list[str]) -> bool:
    address = address.strip().strip("<>").lower()
    if address.count("@") != 1:
        return False
    domain = address.rsplit("@", 1)[1]
    return any(domain == s or domain.endswith("." + s) for s in suffixes)


class SandboxHandler:
    def __init__(self, store: MailStore, suffixes: list[str], log: Callable[[str], None] | None = None,
                 personas=None):
        self.store = store
        self.suffixes = suffixes
        self.log = log or (lambda _msg: None)
        self.denied: list[str] = []
        self.personas = personas

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):  # noqa: N802 (aiosmtpd API)
        if not is_sandbox_address(address, self.suffixes):
            self.denied.append(address)
            self.log(f"RELAY DENIED for {address}")
            return "550 5.7.1 Relay denied: the Leash sandbox only delivers to sandbox domains"
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):  # noqa: N802 (aiosmtpd API)
        raw = envelope.original_content or envelope.content
        if isinstance(raw, str):
            raw = raw.encode("utf-8", "replace")
        for rcpt in envelope.rcpt_tos:
            stored = deliver_inbound(self.store, rcpt, raw, mail_from=envelope.mail_from or "")
            self.log(f"delivered to {rcpt.lower()} ({len(raw)} bytes)")
            if self.personas is not None:
                self.personas.on_delivery(rcpt, stored)
        return "250 Message accepted for delivery (sandbox)"


class SandboxSMTP:
    def __init__(self, store: MailStore, suffixes: list[str], host: str, port: int,
                 log: Callable[[str], None] | None = None, personas=None):
        self.handler = SandboxHandler(store, suffixes, log, personas)
        self.controller = _Controller(self.handler, hostname=host, port=port, ready_timeout=10,
                                      server_hostname=LOCAL_NAME)

    def start(self) -> None:
        self.controller.start()

    def stop(self) -> None:
        try:
            self.controller.stop()
        except Exception:
            pass
