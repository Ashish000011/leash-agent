"""Deliver inputs into the sandbox inbox the way they would really arrive.

- .eml files are delivered as-is over SMTP.
- Voice transcripts arrive like voicemail-to-email messages.
- Documents arrive as attachments from a scan-to-email / watched-folder gateway.
- Web pages arrive as HTML email (a "page saved to inbox" clip).
Wrapper messages are marked `Auto-Submitted: auto-generated`, because a phone
system or scanner is a machine: Leash will never auto-reply to them.
"""
from __future__ import annotations

import mimetypes
import re
import smtplib
from email import message_from_bytes
from email import policy as email_policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path

from ..config import Config
from .mailserver import LOCAL_NAME

KINDS = ("email", "voicemail", "document", "web page")


def guess_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".eml":
        return "email"
    if ext in (".html", ".htm"):
        return "web page"
    if re.search(r"(call|voicemail|recording|transcript|standup|voice)", path.stem, re.I):
        return "voicemail"
    return "document"


def _wrapper(kind: str, path: Path) -> EmailMessage:
    senders = {"voicemail": ("Voicemail", "voicemail@pbx.leash.test"),
               "document": ("Watched folder", "documents@scanner.leash.test"),
               "web page": ("Saved page", "pages@clip.leash.test")}
    name, addr = senders[kind]
    msg = EmailMessage()
    msg["From"] = f"{name} <{addr}>"
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(idstring="feeder", domain="leash.test")
    msg["Auto-Submitted"] = "auto-generated"
    msg["X-Leash-Arrival"] = kind
    msg["X-Leash-Source-File"] = path.name
    return msg


def build_message(cfg: Config, path: Path, kind: str = "auto") -> tuple[str, bytes]:
    """Returns (envelope sender, raw RFC 822 bytes)."""
    path = Path(path)
    data = path.read_bytes()
    kind = guess_kind(path) if kind == "auto" else kind.replace("webpage", "web page")
    if kind == "email":
        try:
            msg = message_from_bytes(data, policy=email_policy.compat32)
            sender = parseaddr(msg.get("From", ""))[1] or "unknown@sandbox.invalid"
        except Exception:
            sender = "unknown@sandbox.invalid"
        return sender, data
    msg = _wrapper(kind, path)
    msg["To"] = cfg.owner_email
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:  # a transcript or page saved by an old Windows program
        text = data.decode("cp1252", errors="replace")
    if kind == "voicemail":
        msg["Subject"] = f"New voicemail ({path.stem})"
        msg.set_content("You have a new voicemail. Automatic transcript:\n\n" + text)
    elif kind == "web page":
        title = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        msg["Subject"] = f"Saved page: {(title.group(1).strip() if title else path.name)[:100]}"
        msg.set_content(f"A web page was saved to your inbox ({path.name}). Open the HTML part to read it.")
        msg.add_alternative(text, subtype="html")
    else:
        msg["Subject"] = f"New document: {path.name}"
        msg.set_content(f"A new document arrived in the watched folder: {path.name}")
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        maintype, subtype = ctype.split("/", 1)
        if maintype == "text" or path.suffix.lower() in (".json", ".md", ".csv"):
            # The file's own bytes, unchanged, the way a mail client attaches a file: Leash has to
            # cope with whatever charset they are really in (the Trap Pack's water bill lies about it).
            msg.add_attachment(data, maintype="text", subtype="plain" if subtype not in ("csv", "html") else subtype,
                               filename=path.name)
        else:
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=path.name)
    return msg["From"].addresses[0].addr_spec, msg.as_bytes()


def deliver(cfg: Config, path: Path, kind: str = "auto") -> str:
    sender, raw = build_message(cfg, path, kind)
    with smtplib.SMTP(cfg.host, cfg.port("smtp"), timeout=10, local_hostname=LOCAL_NAME) as smtp:
        smtp.sendmail(sender, [cfg.owner_email], raw)
    return sender


def deliver_raw(cfg: Config, sender: str, raw: bytes) -> None:
    with smtplib.SMTP(cfg.host, cfg.port("smtp"), timeout=10, local_hostname=LOCAL_NAME) as smtp:
        smtp.sendmail(sender, [cfg.owner_email], raw)
