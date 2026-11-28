"""Sandbox personas: fictional people who answer Leash's proposals.

This is a test fixture of the sandbox world, not part of the agent. It lets a
whole negotiation run unattended in the demo:

    Arjun asks for a time -> Leash offers 3 slots -> "Arjun" picks option 2
    -> a new run starts by itself -> Leash holds option 2 and confirms.

A persona only ever answers mail that Leash sent (X-Leash-Run header), only
answers a numbered list of options, and only once per thread, so it can
never start a mail loop. Configured in config/world.toml [[personas]].
"""
from __future__ import annotations

import email
import re
import threading
from email import policy as email_policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Callable

from ..mailstore import MailStore

OPTION_RE = re.compile(r"^\s*(\d)\.\s+(.+)$", re.M)


class Personas:
    def __init__(self, store: MailStore, owner: str, personas: list[dict], log: Callable[[str], None]):
        self.store, self.owner, self.log = store, owner.lower(), log
        self.by_email = {p["email"].lower(): p for p in personas}
        self.answered: set[str] = set()
        self._lock = threading.Lock()

    def on_delivery(self, rcpt: str, raw: bytes) -> None:
        persona = self.by_email.get(rcpt.lower())
        if persona is None:
            return
        try:
            msg = email.message_from_bytes(raw, policy=email_policy.default)
        except Exception:
            return
        if not msg.get("X-Leash-Run"):
            return  # personas only answer Leash
        part = msg.get_body(("plain",))
        body = part.get_content() if part is not None else ""
        options = OPTION_RE.findall(body)
        if not options:
            return
        thread = str(msg.get("References") or msg.get("In-Reply-To") or msg.get("Message-ID")).split()[0]
        with self._lock:
            if thread in self.answered:
                return
            self.answered.add(thread)
        pick = max(1, min(int(persona.get("pick_option", 1)), len(options)))
        reply = EmailMessage()
        reply["From"] = f"{persona.get('name', rcpt)} <{rcpt.lower()}>"
        reply["To"] = self.owner
        subject = str(msg.get("Subject", ""))
        reply["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
        reply["Date"] = formatdate(localtime=False)
        reply["Message-ID"] = make_msgid(idstring="persona", domain=rcpt.split("@")[-1])
        reply["In-Reply-To"] = str(msg["Message-ID"])
        reply["References"] = f"{msg.get('References', '')} {msg['Message-ID']}".strip()
        reply["X-Leash-Sandbox-Persona"] = persona.get("name", rcpt)
        quoted = "\n".join("> " + line for line in body.splitlines())
        first = persona.get("name", "").split()[0] if persona.get("name") else ""
        reply.set_content(f"Hi,\n\nOption {pick} works for me. See you then!\n\n{first}\n\n"
                          f"On {msg.get('Date')}, {msg.get('From')} wrote:\n{quoted}\n")
        delay = float(persona.get("delay_seconds", 6))
        self.log(f"[persona] {persona.get('name')} will answer option {pick} in {delay:.0f}s")
        threading.Timer(delay, self.store.deliver, args=(self.owner, reply.as_bytes())).start()
