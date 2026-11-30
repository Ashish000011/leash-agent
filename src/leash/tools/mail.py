"""Mail tool: read the owner's sandbox inbox, file messages, send via SMTP.

In real-inbox mode (`leash up --real`, cfg.real) the inbox is the local copy the IMAP poller fills, filing
moves only that local copy, and "send" hands the message to realmail.Outbox: a draft in the real Drafts
folder by default, real SMTP only with LEASH_REAL_SEND=1. The executor calls send() at the same point
either way, after the policy check and the undo window.
"""
from __future__ import annotations

import email
import email.parser
import smtplib
from email import policy as email_policy
from email.message import EmailMessage
from email.utils import parseaddr

from ..config import Config
from ..mailstore import MailStore


class MailTool:
    def __init__(self, cfg: Config, store: MailStore):
        self.cfg = cfg
        self.store = store
        self.owner = cfg.owner_email
        self.host = cfg.host
        self.port = cfg.port("smtp")
        self.outbox = None
        if cfg.real:
            from ..realmail import Outbox, RealSettings
            self.outbox = Outbox(RealSettings.from_env(cfg))

    # ---- inbox (scope mail.read / mail.label) --------------------------------
    def list_new(self) -> list[str]:
        return self.store.list_new(self.owner)

    def claim(self, key: str) -> bytes | None:
        return self.store.claim(self.owner, key)

    def peek_message_id(self, key: str) -> str:
        path = self.store.box(self.owner) / "new" / key
        try:
            with open(path, "rb") as f:
                headers = email.parser.BytesHeaderParser(policy=email_policy.compat32).parse(f)
            return (headers.get("Message-ID") or "").strip()
        except OSError:
            return ""

    def inbound_new(self, is_own) -> tuple[list[str], list[str]]:
        """New mail split into (from the outside world, sent by Leash itself)."""
        inbound, own = [], []
        for key in self.list_new():
            (own if is_own(self.peek_message_id(key)) else inbound).append(key)
        return inbound, own

    def file(self, key: str, folder: str) -> str:
        return str(self.store.file(self.owner, key, folder))

    # ---- send (scope mail.send, irreversible) --------------------------------
    def send(self, msg: EmailMessage, timeout: float = 10.0) -> dict:
        if self.outbox is not None:
            return self._send_real(msg, timeout)
        # local_hostname: the name Leash greets the server with. Without it, smtplib asks the system for this
        # machine's full network name, which can wait for a network timeout on a Mac (see sandbox/mailserver.py).
        with smtplib.SMTP(self.host, self.port, timeout=timeout, local_hostname="localhost") as smtp:
            refused = smtp.send_message(msg)
        return {"message_id": str(msg["Message-ID"]), "refused": {k: str(v) for k, v in refused.items()}}

    def _send_real(self, msg: EmailMessage, timeout: float) -> dict:
        from ..realmail import message_bytes
        res = self.outbox.deliver(msg, timeout=max(timeout, 30.0))
        where = (f"saved as a draft in {res['folder']}; nothing was sent" if res["mode"] == "draft"
                 else f"sent through {res['via']}")
        # A local copy for the dashboard's Sent view, as the sandbox server would have stored it. The
        # X-Leash-Outbox line on top says where the real one is.
        to = parseaddr(str(msg.get("To", "")))[1].lower()
        if to:
            self.store.deliver(to, f"X-Leash-Outbox: {where}\r\n".encode("ascii", "replace") + message_bytes(msg))
        return {"message_id": str(msg["Message-ID"]), "refused": res.get("refused", {}), "mode": res["mode"],
                "where": where}

    def delivered(self, address: str, message_id: str) -> bool:
        """Verification step: did the sandbox server really deliver it?
        Real mode: was the draft found in the Drafts folder (or did the SMTP server accept every recipient)?"""
        if self.outbox is not None:
            return bool(self.outbox.results.get(message_id.strip(), {}).get("verified"))
        for path in self.store.all_messages(address):
            try:
                msg = email.message_from_bytes(path.read_bytes(), policy=email_policy.compat32)
            except Exception:
                continue
            if (msg.get("Message-ID") or "").strip() == message_id.strip():
                return True
        return False
