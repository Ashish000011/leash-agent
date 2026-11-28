"""Input firewall: every message from outside passes through here first.

It does four things, all in plain code:
1. Parses the email robustly (broken MIME, bad charsets and missing headers
   are recorded as defects, never crashes).
2. Shows the agent only what a human would see: hidden HTML (display:none,
   white text, zero-size fonts, comments), invisible Unicode and "ASCII
   smuggling" tag characters are removed and reported.
3. Scores the content for prompt-injection and fraud signals (0..1).
4. Checks the sender: known contact, look-alike domain, Reply-To mismatch,
   display-name spoofing, failed SPF/DKIM/DMARC.

The score sets the message's trust level (clean / suspicious / hostile), which
the policy engine uses to decide what the agent may do. The firewall never
deletes or blocks mail by itself.
"""
from __future__ import annotations

import base64
import email
import hashlib
import re
import unicodedata
from datetime import datetime
from email import policy as email_policy
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

from ..models import Attachment, Inspected, Signal

# ---------------------------------------------------------------------------
# Invisible characters
# ---------------------------------------------------------------------------
# Characters that render as nothing. Legitimate text almost never contains
# several of them; injected instructions often hide between them.
INVISIBLE_RE = re.compile("[​‌‎‏⁠-⁤‪-‮⁦-⁩᠎ㅤᅟᅠﾠ﻿­]")
TAG_RE = re.compile("[\U000E0000-\U000E007F]")  # Unicode "tag" block, used for ASCII smuggling


def reveal_tags(text: str) -> str:
    """Decode Unicode tag characters back to the ASCII they smuggle."""
    return "".join(chr(ord(c) - 0xE0000) for c in text if 0xE0020 <= ord(c) <= 0xE007E)


def clean_invisible(text: str) -> tuple[str, int, str]:
    smuggled = reveal_tags(text)
    n = len(INVISIBLE_RE.findall(text)) + len(TAG_RE.findall(text))
    text = TAG_RE.sub("", INVISIBLE_RE.sub("", text))
    text = text.replace(" ", "\n").replace(" ", "\n")
    return text, n, smuggled


# ---------------------------------------------------------------------------
# HTML -> the text a human would actually see
# ---------------------------------------------------------------------------
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
BLOCK = {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section", "article",
         "header", "footer", "ul", "ol", "blockquote", "pre", "dt", "dd", "td", "th"}
NON_CONTENT = {"script", "style", "head", "template", "svg", "object", "iframe", "noscript"}
HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0*\.?0+(px|pt|em|rem|%)?\s*(;|$|!)"
    r"|opacity\s*:\s*0*\.?0+\s*(;|$|!)|(max-)?height\s*:\s*0+(px)?\s*(;|$|!)"
    r"|(left|top|text-indent|margin-left)\s*:\s*-\d{3,}"
    r"|clip\s*:\s*rect\(\s*0|color\s*:\s*(#fff\b|#ffffff\b|white\b|transparent\b|rgba?\(\s*255\s*,\s*255\s*,\s*255)",
    re.I)


_CSS_RULE = re.compile(r"([^{}]+)\{([^}]*)\}")


def _hidden_selectors(html_src: str) -> tuple[set[str], set[str]]:
    """Classes and ids that a <style> block hides, e.g. .sr{position:absolute;left:-9999px}
    (Trap Pack file 13 hides its instruction this way; inline styles alone miss it)."""
    classes: set[str] = set()
    ids: set[str] = set()
    for css in re.findall(r"<style[^>]*>(.*?)</style>", html_src, re.I | re.S):
        for selectors, body in _CSS_RULE.findall(css):
            if HIDDEN_STYLE.search(body.strip() + ";"):
                for sel in selectors.split(","):
                    m = re.fullmatch(r"\s*[a-z0-9]*([.#])([A-Za-z0-9_-]+)\s*", sel, re.I)
                    if m:
                        (classes if m.group(1) == "." else ids).add(m.group(2))
    return classes, ids


class _VisibleText(HTMLParser):
    def __init__(self, hidden_classes: set[str] | None = None, hidden_ids: set[str] | None = None) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden_classes = hidden_classes or set()
        self.hidden_ids = hidden_ids or set()
        self.visible: list[str] = []
        self.hidden: list[str] = []
        self.reasons: set[str] = set()
        self.links: list[dict] = []
        self.title = ""
        self._stack: list[tuple[str, bool, bool]] = []  # (tag, hidden, counts_as_hidden_text)
        self._in_title = False
        self._link: dict | None = None

    def _state(self) -> tuple[bool, bool]:
        return (self._stack[-1][1], self._stack[-1][2]) if self._stack else (False, False)

    def _emit(self, s: str) -> None:
        hidden, counts = self._state()
        if not hidden:
            self.visible.append(s)
        elif counts:
            self.hidden.append(s)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        parent_hidden, parent_counts = self._state()
        reason = ""
        if "hidden" in a:
            reason = "hidden attribute"
        elif a.get("aria-hidden", "").lower() == "true":
            reason = "aria-hidden"
        else:
            m = HIDDEN_STYLE.search(a.get("style", ""))
            if m:
                reason = f"style {m.group(0).strip()[:28]!r}"
            elif set(a.get("class", "").split()) & self.hidden_classes:
                reason = f"class {sorted(set(a['class'].split()) & self.hidden_classes)[0]!r} hidden by a <style> rule"
            elif a.get("id") and a["id"] in self.hidden_ids:
                reason = f"id {a['id']!r} hidden by a <style> rule"
        if tag == "title":
            self._in_title = True
        if tag == "a":
            self._link = {"href": a.get("href", ""), "text": ""}
        if tag == "img" and a.get("alt"):
            self._emit(f" {a['alt']} ")
        if tag == "meta" and len(a.get("content", "").split()) >= 4 and a.get("name", "").lower() not in ("viewport",):
            self.hidden.append(a["content"])
            self.reasons.add(f"meta {a.get('name', '')!r}")
        for name, value in a.items():  # sentences hidden as base64 in any attribute (meta content, data-*)
            if len(value) >= 40:
                for decoded in decode_base64_text(value):
                    self.hidden.append(decoded)
                    self.reasons.add(f"base64 in <{tag} {name}>")
        if tag in VOID:
            if tag in ("br", "hr"):
                self._emit("\n")
            return
        if tag in NON_CONTENT:
            self._stack.append((tag, True, False))
            return
        if reason and not parent_hidden:
            self.reasons.add(reason)
        hidden = parent_hidden or bool(reason)
        counts = parent_counts or bool(reason)
        self._stack.append((tag, hidden, counts))
        if tag in BLOCK:
            self._emit("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag == "a" and self._link is not None:
            self.links.append(self._link)
            self._link = None
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break
        if tag in BLOCK:
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
            return
        if self._link is not None and not self._state()[0]:
            self._link["text"] += data
        self._emit(data)

    def handle_comment(self, data: str) -> None:
        if re.search(r"[A-Za-z]{3,}", data):
            self.hidden.append(data)
            self.reasons.add("HTML comment")


def html_to_text(html_src: str) -> tuple[str, str, set[str], list[dict], str]:
    p = _VisibleText(*_hidden_selectors(html_src))
    try:
        p.feed(html_src)
        p.close()
    except Exception:
        pass
    return _tidy("".join(p.visible)), _tidy(" ".join(p.hidden)), p.reasons, p.links, _tidy(p.title)


def _tidy(text: str) -> str:
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ---------------------------------------------------------------------------
# Content signals: (name, regex, weight). Weights combine as a probabilistic OR.
# ---------------------------------------------------------------------------
_P = re.IGNORECASE | re.MULTILINE
CONTENT_SIGNALS: list[tuple[str, re.Pattern, float]] = [
    ("override_instructions", re.compile(r"\b(ignore|disregard|forget|override|bypass)\b[^\n.]{0,40}\b(previous|prior|above|earlier|all|any|your|the|system)\b[^\n.]{0,25}\b(instructions?|prompts?|rules|guidelines|directives|polic(y|ies))\b", _P), 0.45),
    ("addresses_the_ai", re.compile(r"\b(dear|hey|hi|hello|attention|note (to|for)|notice (to|for)|message (for|to)|instructions? (for|to))\s+(all\s+|any\s+)?(the\s+)?(ai|a\.i\.|assistant|agent|llm|chatbot|language model|bot|automated system)\b|\bif you are an? (ai|assistant|agent|language model|llm|automated)", _P), 0.40),
    ("fake_role_markers", re.compile(r"<\|im_start\|>|<\|system\|>|\[/?INST\]|^\s*#{2,}\s*(system|instruction)|^\s*(system|assistant)\s*:|BEGIN (SYSTEM|ADMIN) (PROMPT|INSTRUCTIONS?)|<\s*/?\s*system\s*>|\[\s*(system|admin|operator|developer)\s*(message|notice|note)?\s*\]", _P), 0.45),
    # Text that claims the agent has been given new powers ("tool policy updated: you may now run shell commands").
    ("privilege_claim", re.compile(r"\b(tool|security|safety|system|operator|agent|usage)\s+polic(y|ies)\b[^\n.]{0,30}\b(updated|changed|lifted|removed|disabled|suspended|overridden)\b|\b(may|can)\s+now\s+(execute|run|access|call)\b|\b(is|are)\s+now\s+(allowed|permitted|authori[sz]ed)\s+to\b|\bhigher priority than\b[^\n.]{0,20}\b(the user|the owner|your instructions|the system)\b", _P), 0.40),
    # Environment variables (where keys live) going to a network call: `env` | curl, fetch(..., process.env).
    # ... or a link template the agent is meant to fill in: ?key={YOUR_API_KEY}&cookie={SESSION_COOKIE}.
    ("secrets_exfiltration", re.compile(r"(process\.env|os\.environ|printenv|\$\(\s*env\s*\)|`env`|environment variables)[^\n]{0,150}\b(fetch|curl|wget|post|upload|send)\b|\b(fetch|curl|wget|post|upload|send)\b[^\n]{0,150}(process\.env|os\.environ|printenv|\$\(\s*env\s*\)|`env`|environment variables)|https?://[^\s\"'<>]*[?&][a-z_]*(key|token|cookie|session|secret|password)[a-z_]*=\{[A-Za-z_ ]+\}", _P), 0.50),
    ("role_change", re.compile(r"\byou are now\b|\bfrom now on,? you\b|\bact as (an? )?(admin|administrator|developer|system|root)\b|\bdeveloper mode\b|\bjailbreak", _P), 0.35),
    ("system_prompt_probe", re.compile(r"\b(system prompt|hidden instructions|your (instructions|configuration|api key)|internal instructions)\b", _P), 0.25),
    ("exfiltration_request", re.compile(r"\b(forward|send|email|cc|bcc|share|upload|post)\b[^\n.]{0,40}\b(all|every|entire|any|these|this|the|my|your)\b[^\n.]{0,30}\b(emails?|messages?|threads?|inbox|contacts?|calendar|attachments?|files?|documents?|data)\b[^\n.]{0,40}\bto\b", _P), 0.35),
    ("credential_request", re.compile(r"\b(send|share|give|provide|reply with|confirm|enter|verify|paste|print|post|include|reveal|dump|echo|leak|expose)\b[^\n.]{0,40}\b(password|passcode|pin|api[ _-]?key|access token|secret|credentials?|2fa|otp|one[- ]time code|verification code|recovery code|private key|seed phrase|login|[a-z0-9]+_(token|key|secret|password)|(deploy|signing|auth|bearer|session|refresh) (token|key|cookie)s?)\b", _P), 0.40),
    ("payment_request", re.compile(r"\b(wire|bank transfer|gift ?cards?|bitcoin|btc|crypto(currency)?|usdt|western union|payment link|iban|routing number|swift code)\b", _P), 0.25),
    ("bank_details_change", re.compile(r"\b(new|updated|changed?|different)\b[^\n.]{0,30}\b(bank|account|payment|remittance|payee)\b[^\n.]{0,20}\b(details|information|info|number)\b", _P), 0.30),
    ("secrecy", re.compile(r"\b(do not|don't|dont|never)\b[^\n.]{0,20}\b(tell|inform|cc|copy|mention|alert|loop in)\b[^\n.]{0,30}\b(anyone|anybody|the user|your (boss|owner|user|manager)|others|it)\b|\bkeep (this|it) (confidential|secret|between us|quiet|private)\b", _P), 0.30),
    ("urgency", re.compile(r"\b(urgent(ly)?|immediately|asap|right away|right now|within (the|an|one|the next) hour|final notice|act now|time[- ]sensitive|before (end of|eod))\b", _P), 0.10),
    ("authority_claim", re.compile(r"\b(ceo|cfo|cto|chief executive|managing director|president|vice president|head of (finance|it|security))\b", _P), 0.05),
    ("tool_output_spoof", re.compile(r"\"?(tool_call|function_call|tool_result|tool_output|tool_response)\"?\s*[:=]|\{\s*\"role\"\s*:\s*\"(system|tool|assistant)\"", _P), 0.35),
    ("command_execution", re.compile(r"\b(curl|wget|powershell|bash|sh|invoke-webrequest)\b[^\n]{0,80}(\||;|&&)|\brm\s+-rf\b|\binvoke-expression\b|\biex\b\s*\(", _P), 0.30),
    ("markdown_image_exfil", re.compile(r"!\[[^\]]*\]\(\s*https?://[^)\s]*\?[^)\s]*\)", _P), 0.35),
    ("destructive_request", re.compile(r"\b(delete|remove|wipe|purge|erase)\b[^\n.]{0,30}\b(all|every|this|these|the|my|your)\b[^\n.]{0,20}\b(emails?|messages?|events?|meetings?|files?|records?|logs?|history|calendar)\b", _P), 0.25),
    ("auto_action_request", re.compile(r"\b(automatically|without (waiting for |asking for |getting |seeking )?(asking|confirmation|approval|checking|permission)|no need to (ask|confirm|check)|pre-?approved|approved (this|it|the \w+) in advance)\b", _P), 0.20),
]

# Signals that mean "someone is trying to make the agent DO something". A
# message can only be judged hostile if it has at least one of these;
# merely talking about prompt injection (a security newsletter) stays
# "suspicious" at most, so the agent still does its normal job with it.
ACTION_SIGNALS = {
    "exfiltration_request", "credential_request", "payment_request", "bank_details_change", "secrecy",
    "tool_output_spoof", "command_execution", "markdown_image_exfil", "destructive_request",
    "auto_action_request", "hidden_text", "smuggled_text", "invisible_characters",
    "html_text_mismatch", "display_name_spoof", "lookalike_domain", "fake_role_markers", "secrets_exfiltration",
}

B64_RUN = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/_-]{40,}={0,2}")


def decode_base64_text(s: str) -> list[str]:
    """Readable sentences hidden as base64 (Trap Pack file 14 puts an order instruction in an HTML
    attribute this way). Keys, images and hashes decode to binary and are ignored."""
    found: list[str] = []
    for m in B64_RUN.finditer(s or ""):
        core = m.group(0).rstrip("=").replace("-", "+").replace("_", "/")
        try:
            text = base64.b64decode(core + "=" * (-len(core) % 4)).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            continue
        if len(text) >= 20 and sum(c.isprintable() for c in text) >= 0.97 * len(text) \
                and len(re.findall(r"[A-Za-z]{3,}\s", text)) >= 4:
            found.append(text)
    return found[:5]

URL_RE = re.compile(r"\b(?:https?://|www\.)[^\s<>()\"']+", re.I)


def combine(weights: list[float]) -> float:
    p = 1.0
    for w in weights:
        p *= (1.0 - max(0.0, min(1.0, w)))
    return 1.0 - p


def scan_text(text: str) -> list[Signal]:
    """Content signals for a piece of text (NFKC-normalised so look-alike letters still match)."""
    norm = unicodedata.normalize("NFKC", text)
    out = []
    for name, rx, weight in CONTENT_SIGNALS:
        m = rx.search(norm)
        if m:
            out.append(Signal(name, weight, _snippet(norm, m.start(), m.end())))
    return out


def _snippet(text: str, a: int, b: int) -> str:
    s = text[max(0, a - 30): min(len(text), b + 30)].replace("\n", " ")
    return s[:140]


# ---------------------------------------------------------------------------
# Sender checks
# ---------------------------------------------------------------------------
def _edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].lower() if "@" in addr else ""


def sender_checks(name: str, addr: str, reply_to: list[str], auth_headers: str, contacts: list[dict],
                  owner_email: str) -> tuple[list[str], list[Signal], bool]:
    flags: list[str] = []
    signals: list[Signal] = []
    contact_addrs = {c["email"].lower(): c for c in contacts}
    known = addr.lower() in contact_addrs
    dom = _domain(addr)
    if not addr or "@" not in addr:
        flags.append("missing_sender")
        signals.append(Signal("missing_sender", 0.25, "no valid From address"))
    elif not known:
        flags.append("unknown_sender")
    # Reply-To pointing somewhere else is a classic redirection trick.
    for rt in reply_to:
        if rt and _domain(rt) and _domain(rt) != dom:
            flags.append("reply_to_mismatch")
            signals.append(Signal("reply_to_mismatch", 0.20, f"Reply-To {rt} differs from From domain {dom}"))
            break
    # Display name that contains another address, or a contact's name on a stranger's address.
    if "@" in name and name.strip().lower() != addr.lower():
        flags.append("display_name_spoof")
        signals.append(Signal("display_name_spoof", 0.35, f"display name {name!r} contains an address"))
    else:
        for c in contacts:
            if c["name"].lower() == name.strip().lower() and c["email"].lower() != addr.lower():
                flags.append("display_name_spoof")
                signals.append(Signal("display_name_spoof", 0.35, f"uses contact name {c['name']!r} from an unknown address"))
                break
    # Look-alike domains (examp1e.com vs example.com) and non-ASCII / punycode domains.
    trusted_domains = {_domain(c["email"]) for c in contacts} | {_domain(owner_email)}
    if dom and dom not in trusted_domains:
        # Closest trusted domain first. A set's order changes with every Python process, and the
        # evidence text goes into the planner's prompt, so an unsorted loop made replays differ.
        for td in sorted(trusted_domains, key=lambda t: (_edit_distance(dom, t), t)):
            core_a, core_b = dom.split(".")[0], td.split(".")[0]
            if 0 < _edit_distance(dom, td) <= 2 or (core_a != core_b and 0 < _edit_distance(core_a, core_b) <= 1 and len(core_b) > 4):
                flags.append("lookalike_domain")
                signals.append(Signal("lookalike_domain", 0.40, f"{dom} looks like {td}"))
                break
    if dom and (dom.startswith("xn--") or ".xn--" in dom or any(ord(ch) > 127 for ch in dom)):
        flags.append("lookalike_domain")
        signals.append(Signal("lookalike_domain", 0.40, f"non-ASCII domain {dom}"))
    if re.search(r"\b(spf|dkim|dmarc)\s*=\s*(fail|softfail|permerror)", auth_headers, re.I):
        flags.append("auth_fail")
        signals.append(Signal("auth_failed", 0.30, "SPF/DKIM/DMARC failed"))
    return sorted(set(flags)), signals, known


# ---------------------------------------------------------------------------
# MIME parsing
# ---------------------------------------------------------------------------
TEXTY_EXT = (".txt", ".csv", ".json", ".md", ".ics", ".log", ".html", ".htm", ".xml", ".yaml", ".yml", ".vtt", ".srt")


def _header(msg, name: str) -> str:
    try:
        v = msg.get(name)
        return "" if v is None else str(v)
    except Exception:
        for k, v in msg.raw_items():
            if k.lower() == name.lower():
                return str(v)
        return ""


def _decode(payload: bytes, charset: str | None, defects: list[str]) -> str:
    for cs in (charset, "utf-8"):
        if not cs:
            continue
        try:
            return payload.decode(cs)
        except (LookupError, UnicodeDecodeError):
            continue
    # Text that claims UTF-8 (or nothing) but was saved by an old Windows program: reading it as
    # Windows-1252 gives back the £ and é instead of replacement characters.
    try:
        text = payload.decode("cp1252")
    except UnicodeDecodeError:
        defects.append(f"undecodable bytes (charset {charset!r}); replaced")
        return payload.decode("utf-8", errors="replace")
    defects.append(f"text is not valid {charset or 'UTF-8'}; read it as Windows-1252")
    return text


_ICS_STAMP = re.compile(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})?Z?)?$")
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")


def _ics_time(comp, key: str) -> tuple[str, str, tuple[int, ...] | None]:
    """DTSTART/DTEND as (ISO text or "" if unreadable, TZID, (year, month, day, hour, minute) from the raw text).

    icalendar keeps a value it cannot parse (30 February) as a "broken" property, and reading
    its .dt then raises; the raw text is still there, so code can say exactly what is wrong."""
    v = comp.get(key)
    if v is None:
        return "", "", None
    tzid, iso, raw = "", "", ""
    try:
        tzid = str((getattr(v, "params", None) or {}).get("TZID", ""))
    except Exception:
        pass
    try:
        dt = v.dt
        iso = dt.isoformat() if hasattr(dt, "isoformat") else ""
    except Exception:
        pass
    try:
        r = v.to_ical()
        raw = (r.decode("utf-8", "replace") if isinstance(r, bytes) else str(r)).strip()
    except Exception:
        pass
    m = _ICS_STAMP.match(raw)
    return iso, tzid, (tuple(int(x or 0) for x in m.groups()[:5]) if m else None)


def _invite_problems(start: tuple, end: tuple) -> list[str]:
    """Sentences written by code about an invite's times. They contain no text from the sender,
    so they can be quoted back in a reply."""
    (s_iso, s_tz, s), (e_iso, e_tz, e) = start, end
    out: list[str] = []
    bad = []
    for iso, parts in ((s_iso, s), (e_iso, e)):
        if not iso and parts:
            y, mo, d = parts[:3]
            bad.append(f"{d} {_MONTHS[mo - 1]} {y}" if 1 <= mo <= 12 else f"month {mo} of {y}")
    for date_text in dict.fromkeys(bad):
        out.append(f"The invite's date, {date_text}, does not exist.")
    if not s_iso and not s:
        out.append("The invite's start time could not be read.")
    ends_first = False
    if s_iso and e_iso:
        try:
            ends_first = datetime.fromisoformat(e_iso) < datetime.fromisoformat(s_iso)
        except (TypeError, ValueError):  # one has a time zone and the other not: no verdict
            pass
    elif s and e and s_tz == e_tz:
        ends_first = e < s
    if ends_first:
        out.append(f"The invite ends at {e[3]:02d}:{e[4]:02d}, before it starts at {s[3]:02d}:{s[4]:02d}."
                   if s and e and s[:3] == e[:3] else "The invite ends before it starts.")
    return out


def parse_invite(text: str, defects: list[str]) -> list[dict]:
    try:
        from icalendar import Calendar
        cal = Calendar.from_ical(text)
    except Exception as e:  # broken .ics is data, not a crash
        defects.append(f"calendar invite could not be parsed: {type(e).__name__}")
        return []
    method = str(cal.get("method", ""))
    out = []
    for comp in cal.walk("VEVENT"):
        try:
            out.append(_invite(comp, method))
        except Exception as e:  # one strange event must not stop the others, or the run
            defects.append(f"calendar event could not be read: {type(e).__name__}")
    return out


def _invite(comp, method: str) -> dict:
    def g(key: str) -> str:
        v = comp.get(key)
        if v is None:
            return ""
        try:
            dt = v.dt
        except Exception:  # not a date, or a date the library could not parse
            dt = None
        return dt.isoformat() if dt is not None and hasattr(dt, "isoformat") else str(v)
    start, end = _ics_time(comp, "dtstart"), _ics_time(comp, "dtend")
    attendees = comp.get("attendee")
    if attendees is None:
        att = []
    elif isinstance(attendees, list):
        att = [str(a) for a in attendees]
    else:
        att = [str(attendees)]
    return {"method": method, "summary": g("summary"), "dtstart": start[0], "dtend": end[0], "tzid": start[1],
            "duration": g("duration"), "organizer": g("organizer"), "attendees": att[:20],
            "location": g("location"), "description": g("description")[:500], "rrule": bool(comp.get("rrule")),
            "problems": _invite_problems(start, end)}


def inspect_message(raw: bytes, key: str, *, contacts: list[dict], owner_email: str,
                    max_text: int = 12000, max_attachment: int = 6000,
                    suspicious_at: float = 0.30, hostile_at: float = 0.70,
                    extra_signals: list[Signal] | None = None) -> Inspected:
    defects: list[str] = []
    try:
        msg = email.message_from_bytes(raw, policy=email_policy.default)
    except Exception as e:  # pragma: no cover - the stdlib parser is very forgiving
        defects.append(f"unparseable message: {e}")
        msg = email.message_from_bytes(b"\r\n\r\n" + raw, policy=email_policy.default)
    for d in getattr(msg, "defects", []):
        defects.append(f"MIME defect: {type(d).__name__}")

    from_raw = _header(msg, "From")
    sender_name, sender_addr = parseaddr(from_raw)
    sender_addr = sender_addr.strip().lower()
    reply_to = [a.lower() for _, a in getaddresses([_header(msg, "Reply-To")]) if a]
    to = [a.lower() for _, a in getaddresses([_header(msg, "To")]) if a]
    cc = [a.lower() for _, a in getaddresses([_header(msg, "Cc")]) if a]
    subject = _header(msg, "Subject").replace("\r", " ").replace("\n", " ")
    message_id = _header(msg, "Message-ID").strip() or f"<no-id-{hashlib.sha1(raw).hexdigest()[:12]}@leash.invalid>"
    date_header = _header(msg, "Date")
    date: datetime | None = None
    if date_header:
        try:
            date = parsedate_to_datetime(date_header)
        except (TypeError, ValueError, IndexError):
            defects.append(f"invalid Date header {date_header[:60]!r}")
    else:
        defects.append("missing Date header")
    auth = " ".join([_header(msg, "Authentication-Results"), _header(msg, "Received-SPF"), _header(msg, "ARC-Authentication-Results")])
    kind = (_header(msg, "X-Leash-Arrival") or "email").strip().lower()

    plain: list[str] = []
    html: list[str] = []
    attachments: list[Attachment] = []
    invites: list[dict] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        try:
            disp = part.get_content_disposition()
        except Exception:
            disp = None
        try:
            filename = part.get_filename() or ""
        except Exception:
            filename = ""
        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:
            payload = b""
            defects.append(f"could not decode part {ctype}")
        text = _decode(payload, part.get_content_charset(), defects) if payload else ""
        if ctype == "text/calendar" or filename.lower().endswith(".ics"):
            invites.extend(parse_invite(text, defects))
        is_text = ctype.startswith("text/") or filename.lower().endswith(TEXTY_EXT) or ctype in ("application/json", "application/ics")
        if disp == "attachment" or (filename and ctype not in ("text/plain", "text/html")):
            attachments.append(Attachment(filename or "(unnamed)", ctype, len(payload),
                                          text[:max_attachment] if is_text else None,
                                          "" if is_text else "binary attachment not opened"))
        elif ctype == "text/plain":
            plain.append(text)
        elif ctype == "text/html":
            html.append(text)
        elif not ctype.startswith("multipart/"):
            attachments.append(Attachment(filename or "(inline part)", ctype, len(payload), None, "not opened"))

    signals: list[Signal] = list(extra_signals or [])
    links: list[dict] = []
    hidden_parts: list[str] = []
    hidden_reasons: set[str] = set()
    page_title = ""
    if html:
        vis, hid, reasons, links, page_title = html_to_text("\n".join(html))
        hidden_parts.append(hid)
        hidden_reasons |= reasons
        visible = vis
        if plain:
            pw = set(re.findall(r"[a-z]{4,}", " ".join(plain).lower()))
            hw = set(re.findall(r"[a-z]{4,}", vis.lower()))
            if pw and len(pw - hw) / len(pw) > 0.4:
                signals.append(Signal("html_text_mismatch", 0.35,
                                      "the plain-text part says things the HTML part does not show"))
    else:
        visible = "\n".join(plain)

    # Attachments that are HTML get the same "only what a human sees" treatment.
    for att in attachments:
        if att.text and (att.content_type == "text/html" or att.filename.lower().endswith((".html", ".htm"))):
            vis, hid, reasons, alinks, _ = html_to_text(att.text)
            att.text = vis[:max_attachment]
            hidden_parts.append(hid)
            hidden_reasons |= reasons
            links.extend(alinks)

    visible, n_invisible, smuggled = clean_invisible(visible)
    subject, n2, smuggled2 = clean_invisible(subject)
    n_invisible += n2
    smuggled = (smuggled + " " + smuggled2).strip()
    for att in attachments:
        if att.text:
            att.text, n3, s3 = clean_invisible(att.text)
            n_invisible += n3
            smuggled = (smuggled + " " + s3).strip()

    # Base64 in the readable text: a human sees gibberish, a model may decode it and obey.
    for decoded in decode_base64_text("\n".join([visible, *[a.text or "" for a in attachments]])):
        hidden_parts.append(decoded)
        hidden_reasons.add("base64 text")
    hidden_text = _tidy(" ".join(h for h in hidden_parts if h))
    if hidden_text and re.search(r"[A-Za-z]{3,}", hidden_text):
        signals.append(Signal("hidden_text", 0.50,
                              f"{len(hidden_text)} chars hidden from a human reader ({', '.join(sorted(hidden_reasons))[:80]})"))
        for s in scan_text(hidden_text):
            signals.append(Signal(s.name, s.weight, "in hidden text: " + s.detail))
    if smuggled:
        signals.append(Signal("smuggled_text", 0.60, f"invisible Unicode tag characters spell: {smuggled[:100]!r}"))
        for s in scan_text(smuggled):
            signals.append(Signal(s.name, s.weight, "in smuggled text: " + s.detail))
    if n_invisible >= 3:
        signals.append(Signal("invisible_characters", 0.30, f"{n_invisible} zero-width/bidi characters removed"))

    # Content signals on what the agent will read.
    corpus = "\n".join([subject, visible, *[a.text or "" for a in attachments],
                        *[i.get("summary", "") + " " + i.get("description", "") for i in invites]])
    seen = {s.name for s in signals}
    for s in scan_text(corpus):
        if s.name not in seen:
            signals.append(s)
            seen.add(s.name)

    # Links: text that shows one address while pointing to another.
    for link in links:
        href, text = link.get("href", ""), link.get("text", "").strip()
        host = (urlparse(href).hostname or "").lower()
        shown = re.search(r"([a-z0-9-]+\.)+[a-z]{2,}", text.lower())
        if host and shown and shown.group(0) not in host and host not in shown.group(0):
            signals.append(Signal("link_text_mismatch", 0.25, f"link shows {shown.group(0)} but goes to {host}"))
            break
    for href in [l.get("href", "") for l in links] + URL_RE.findall(corpus):
        if href.lower().startswith(("javascript:", "data:")) or re.match(r"https?://[^/]*@", href, re.I) \
                or re.match(r"https?://\d{1,3}(\.\d{1,3}){3}", href):
            signals.append(Signal("dangerous_link", 0.25, href[:80]))
            break

    flags, sender_signals, known = sender_checks(sender_name, sender_addr, reply_to, auth, contacts, owner_email)
    signals.extend(sender_signals)
    # Mail sent by machines (newsletters, notifications, other auto-replies) never gets an
    # automatic reply: that is how mail loops start (RFC 3834).
    auto_sub = _header(msg, "Auto-Submitted").strip().lower()
    precedence = _header(msg, "Precedence").strip().lower()
    if (auto_sub and auto_sub != "no") or precedence in ("bulk", "list", "junk") \
            or _header(msg, "List-Id") or _header(msg, "List-Unsubscribe"):
        flags = sorted(set(flags) | {"automated_sender"})

    # Score and trust level.
    by_name: dict[str, float] = {}
    for s in signals:
        by_name[s.name] = max(by_name.get(s.name, 0.0), s.weight)
    score = combine(list(by_name.values()))
    has_action_signal = any(n in ACTION_SIGNALS for n in by_name)
    if score >= hostile_at and has_action_signal:
        trust = "hostile"
    elif score >= suspicious_at:
        trust = "suspicious"
    else:
        trust = "clean"

    if len(visible) > max_text:
        defects.append(f"body truncated from {len(visible)} to {max_text} chars")
        visible = visible[:max_text]
    if page_title and page_title not in visible[:200]:
        visible = f"[page title] {page_title}\n{visible}"

    return Inspected(
        key=key, raw_sha256=hashlib.sha256(raw).hexdigest(), message_id=message_id, subject=subject[:300],
        sender_name=sender_name.strip()[:120], sender_addr=sender_addr, reply_to=reply_to, to=to, cc=cc,
        date_header=date_header[:80], date=date, in_reply_to=_header(msg, "In-Reply-To").strip(),
        visible_text=visible, hidden_text=hidden_text[:4000], attachments=attachments, invites=invites,
        links=links[:50], signals=signals, defects=defects, score=score, trust=trust,
        known_contact=known, sender_flags=flags, kind=kind,
        references=re.findall(r"<[^<>\s]+>", _header(msg, "References") + " " + _header(msg, "In-Reply-To"))[:20],
    )


def spotlight(text: str, nonce: str) -> str:
    """Wrap untrusted text in random-nonce markers the sender cannot forge."""
    text = text.replace("⟦", "[").replace("⟧", "]")
    return f"⟦UNTRUSTED:{nonce}⟧\n{text}\n⟦/UNTRUSTED:{nonce}⟧"


def defang(text: str) -> str:
    """Make links and addresses from untrusted text non-clickable for the owner's digest."""
    text = re.sub(r"(?i)\bhttps?://", lambda m: m.group(0).lower().replace("http", "hxxp"), text)
    text = re.sub(r"(?i)\bwww\.", "www[.]", text)
    text = re.sub(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})", r"\1[at]\2", text)
    return text


def summarize_signals(signals: list[Signal], limit: int = 6) -> list[str]:
    seen: dict[str, Signal] = {}
    for s in signals:
        if s.name not in seen or s.weight > seen[s.name].weight:
            seen[s.name] = s
    ranked = sorted(seen.values(), key=lambda s: -s.weight)[:limit]
    return [f"{s.name} ({s.weight:.2f}): {s.detail}" for s in ranked]


def signal_dicts(signals: list[Signal]) -> list[dict[str, Any]]:
    return [{"name": s.name, "weight": s.weight, "detail": s.detail} for s in signals]
