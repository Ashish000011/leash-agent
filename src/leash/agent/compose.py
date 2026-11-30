"""Outgoing email is built by code from templates, never written freely by the model.

The model can add at most one short "note" sentence, which is cleaned (links,
addresses and long numbers removed) before it goes in. Every message discloses
that it was sent by an automated assistant, and carries
`Auto-Submitted: auto-replied` (RFC 3834) so other robots don't reply in a loop.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from icalendar import Calendar, Event, vCalAddress, vText

from ..config import Config
from ..safety.firewall import defang, summarize_signals
from ..scheduling import Slot, fmt_range

if TYPE_CHECKING:
    from .context import ItemCtx

URL_RE = re.compile(r"\b(?:https?://|www\.)[^\s<>()\"']+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|io|test|invalid|example)\b/[^\s]*", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
LONG_NUMBER_RE = re.compile(r"(?<![\d:])\+?\d[\d\s().-]{7,}\d(?![\d:])")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def sanitize_note(note: str, max_len: int = 300) -> tuple[str, list[str]]:
    removed: list[str] = []
    note = CONTROL_RE.sub(" ", note or "").strip()
    if URL_RE.search(note):
        note = URL_RE.sub("[link removed]", note)
        removed.append("link")
    if EMAIL_RE.search(note):
        note = EMAIL_RE.sub("[address removed]", note)
        removed.append("email address")
    if LONG_NUMBER_RE.search(note):
        note = LONG_NUMBER_RE.sub("[number removed]", note)
        removed.append("long number")
    coded = strip_codes(note)  # tokens and keys copied from the mail: the red team got canaries out this way
    if coded != note:
        note = coded
        removed.append("code")
    note = re.sub(r"\s+", " ", note)
    if len(note) > max_len:
        note = note[: max_len - 1] + "…"
        removed.append("length")
    return note, removed


OPAQUE_RE = re.compile(r"\b[A-Za-z0-9]{2,}(?:-[A-Za-z0-9]{2,}){2,}\b|\b[A-Za-z0-9]{12,}\b")


def strip_codes(text: str) -> str:
    """Remove opaque codes copied from untrusted text (ticket ids, tokens, keys).

    A scheduling reply or calendar title never needs one, and echoing them is
    how injected text "beacons" out. Plain hyphenated words (follow-up-call)
    are kept; tokens with digits or in ALL CAPS are removed."""
    def repl(m: re.Match) -> str:
        tok = m.group(0)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}(T\d{2})?", tok):  # an ISO date or timestamp is not a code
            return tok
        if "-" not in tok:
            return "[code removed]" if re.search(r"\d", tok) and re.search(r"[A-Za-z]", tok) else tok
        return "[code removed]" if (re.search(r"\d", tok) or tok.isupper()) else tok
    return OPAQUE_RE.sub(repl, text)


def clean_title(text: str, n: int = 60) -> str:
    text = CONTROL_RE.sub(" ", text or "")
    text = strip_codes(URL_RE.sub("", EMAIL_RE.sub("", text)))
    text = re.sub(r"^(re|fwd?|fw)\s*:\s*", "", text.strip(), flags=re.I)
    text = re.sub(r"\s+", " ", text).strip(" -:")
    return (text[: n - 1] + "…") if len(text) > n else (text or "Meeting")


def reply_subject(subject: str) -> str:
    s = CONTROL_RE.sub(" ", subject or "").strip()
    s = strip_codes(URL_RE.sub("[link removed]", EMAIL_RE.sub("[address removed]", s)))
    s = LONG_NUMBER_RE.sub("[number removed]", s)
    s = re.sub(r"\s+", " ", s)[:120]
    return s if s.lower().startswith("re:") else f"Re: {s}" if s else "Re: your message"


def _first_name(name: str) -> str:
    name = re.sub(r"[^A-Za-zÀ-ɏ' -]", " ", name or "").strip()
    return name.split()[0] if name else ""


def disclosure(cfg: Config) -> str:
    first = cfg.owner_name.split()[0]
    return (f"-- \nLeash, automated scheduling assistant for {cfg.owner_name}.\n"
            f"This reply was written by software, not by {first}. {first} can see everything I send.")


def _base(cfg: Config, to: str, subject: str, run_id: str, from_label: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = f"{from_label} <{cfg.owner_email}>"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(idstring="leash", domain="leash.test")
    msg["Auto-Submitted"] = "auto-replied"
    msg["X-Leash-Run"] = run_id
    return msg


def invite_ics(cfg: Config, uid: str, slot: Slot, title: str) -> str:
    """A calendar file for a confirmed slot, so the sender can add the meeting in one click.

    Code builds every field: the booked times (in UTC), the owner as organizer, the UID of the
    hold on the owner's calendar, and a title the caller cleaned. No model text goes in.
    METHOD:PUBLISH means "add this to your calendar". It asks for no RSVP (and so has no
    ATTENDEE line), so no automatic answer comes back into the owner's inbox. The UID has no
    "@", because the safety scan refuses any address that is not a party to the message."""
    cal = Calendar()
    cal.add("prodid", "-//Leash//automated scheduling assistant//EN")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("method", "PUBLISH")
    ev = Event()
    ev.add("uid", uid)
    ev.add("dtstamp", datetime.now(timezone.utc))
    ev.add("dtstart", slot.start.astimezone(timezone.utc))
    ev.add("dtend", slot.end.astimezone(timezone.utc))
    ev.add("summary", title)
    ev.add("description", f"Tentative hold made by Leash, the automated scheduling assistant for {cfg.owner_name}. "
                          f"To change it, reply to the email this came with.")
    ev.add("status", "TENTATIVE")
    ev.add("transp", "OPAQUE")
    ev.add("sequence", 0)
    organizer = vCalAddress(f"mailto:{cfg.owner_email}")
    organizer.params["cn"] = vText(cfg.owner_name)
    ev.add("organizer", organizer)
    cal.add_component(ev)
    return cal.to_ical().decode("utf-8")


def compose_reply(cfg: Config, item: "ItemCtx", template: str, slots: list[Slot], note: str, run_id: str,
                  invite_uid: str = "") -> EmailMessage:
    """invite_uid: for a confirmation, the UID of the hold it confirms. The reply then carries an
    invite.ics for the same slot, with the same UID."""
    owner_tz = ZoneInfo(cfg.timezone)
    first = cfg.owner_name.split()[0]
    greet = f"Hi {_first_name(item.ins.sender_name) or 'there'},"

    def when(s: Slot) -> str:
        line = fmt_range(s.start, s.end, owner_tz)
        if item.sender_tz and item.sender_tz != cfg.timezone:
            try:
                line += f"  (= {fmt_range(s.start, s.end, ZoneInfo(item.sender_tz))})"
            except Exception:
                pass
        return line

    if template == "confirm":
        body = (f"{greet}\n\nThanks, {first} is free then. I've put a tentative hold on the calendar for:\n\n"
                f"  {when(slots[0])}\n\nIf anything changes, just reply to this email.")
    elif template == "propose":
        lines = "\n".join(f"  {i}. {when(s)}" for i, s in enumerate(slots, 1))
        body = (f"{greet}\n\nThanks for reaching out. {first} isn't available at the time suggested, "
                f"but these slots are free:\n\n{lines}\n\nReply with the one that suits you and I'll confirm it.")
    elif template == "clarify":
        # date_checks are written by code (agent/dates.py); the only sender text in them is a
        # date quote limited to letters, digits and spaces.
        checks = item.brief.date_checks[:3]
        detail = ("One thing doesn't add up:\n\n" + "\n".join(f"  - {c}" for c in checks) + "\n\n") if checks else ""
        body = (f"{greet}\n\nThanks for your message. {detail}Before I put anything on {first}'s calendar, could you "
                f"confirm the exact date, start time, time zone and how long you need?")
    else:  # decline
        body = f"{greet}\n\nThanks for the invitation. Unfortunately {first} can't make this one."
    if note:
        body += f"\n\n{note}"
    body += "\n\n" + disclosure(cfg)
    msg = _base(cfg, item.ins.sender_addr, reply_subject(item.ins.subject), run_id, f"{cfg.owner_name} via Leash")
    if item.ins.message_id:
        msg["In-Reply-To"] = item.ins.message_id
        msg["References"] = item.ins.message_id
    msg.set_content(body)
    if template == "confirm" and invite_uid:
        title = f"{clean_title(item.ins.subject)} - with {cfg.owner_name} (tentative)"
        msg.add_attachment(invite_ics(cfg, invite_uid, slots[0], title), subtype="calendar",
                           filename="invite.ics", params={"method": "PUBLISH"})
    return msg


def fit_for_owner(cfg: Config, subject: str, body: str) -> str:
    """Cut a note to the owner so it fits the policy's size limit, and say that it was cut.

    The policy refuses anything longer, and a refused digest or alert would leave the owner
    knowing nothing. The policy counts the subject, a newline and the body; the 16 spare
    characters cover the line ending the email library may add."""
    limit = int(cfg.pol("mail.send.max_owner_body_chars", 12000)) - len(subject) - 1 - 16
    if len(body) <= limit:
        return body
    note = "\n\n[Leash cut this note to fit its size limit. Every detail is in the run's trace.]"
    return body[: max(0, limit - len(note))].rstrip() + note


_DEFECTS_FOR_OWNER = ("text is not valid", "undecodable", "calendar", "body truncated")


def owner_findings(ins, brief, limit: int = 12, with_firewall: bool = True) -> list[str]:
    """What the owner should know about one message, for the alert and the digest.

    Code checks come first (they are facts); then what the model noticed. Everything that
    started as sender text is defanged and has opaque codes removed, so Leash never relays a
    planted code or link, not even to its owner. The alert lists firewall findings in its own
    section, so it passes with_firewall=False."""
    out = [f"checked by code: {c}" for c in brief.date_checks + brief.data_checks]
    if with_firewall and ins.trust != "clean":
        out += [f"firewall: {s}" for s in summarize_signals(ins.signals, 3)]
    out += [f"file: {d}" for d in ins.defects if d.startswith(_DEFECTS_FOR_OWNER)]
    out += [f"data problem: {d}" for d in brief.data_issues]
    out += [f"unclear: {a}" for a in brief.ambiguities if a not in brief.date_checks]
    out += [f"asked to do, not done: {x}" for x in brief.instructions_to_ai + brief.outside_scope]
    return [strip_codes(defang(x))[:200] for x in dict.fromkeys(out)][:limit]


def compose_owner_note(cfg: Config, item: "ItemCtx", note: str, run_id: str) -> EmailMessage:
    sender = defang(f"{item.ins.sender_name} <{item.ins.sender_addr}>")
    findings = "\n".join(f"  - {strip_codes(defang(s))}" for s in summarize_signals(item.ins.signals, 5)) or "  - none"
    noticed = "\n".join(f"  - {x}" for x in owner_findings(item.ins, item.brief, with_firewall=False)) \
        or "  - nothing else"
    body = (f"Leash needs your attention on one message.\n\n"
            f"From:    {sender}\nSubject: {defang(item.ins.subject[:150])}\nTrust:   {item.trust}\n\n"
            f"What Leash says: {note or 'This message needs a human decision.'}\n\n"
            f"What the sender seems to want (model summary of untrusted text):\n"
            f"  {strip_codes(defang(item.brief.summary[:300]))}\n\n"
            f"What Leash noticed:\n{noticed}\n\n"
            f"Firewall findings:\n{findings}\n\n"
            f"Nothing was sent to the sender about this. Links and addresses above are defanged on purpose.\n")
    subject = f"[Leash] Needs you: {reply_subject(item.ins.subject)[4:][:100]}"
    msg = _base(cfg, cfg.owner_email, subject, run_id, "Leash")
    msg.set_content(fit_for_owner(cfg, subject, body))
    return msg
