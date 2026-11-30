"""The policy engine: every action gets allow / approve / deny, in code.

    allow   - runs now (reversible) or after the undo window (irreversible)
    approve - waits for a human (`leash approve <id>` or the dashboard)
    deny    - never runs; the reason is logged in the trace

Rules are checked in this order, and the first one that bites decides:
 1. kill switch engaged            -> deny
 2. scope not granted              -> deny
 3. message is hostile             -> deny everything except label/notify-owner
 4. per-tool rules (recipients, contacts-only mode if on, rate limits, slot validity, DLP)
 5. suspicious message + irreversible action -> approve
 6. risk budget ("leash length") exhausted   -> approve
The model can't see or change any of this. It can only make the agent
*more* careful (by reporting suspicious content), never less.
"""
from __future__ import annotations

from datetime import datetime

from ..config import Config
from ..killswitch import KillSwitch
from ..models import Action, Verdict
from ..scheduling import Scheduler
from .dlp import scan_outbound

RISKY_SENDER_FLAGS = {"reply_to_mismatch", "lookalike_domain", "display_name_spoof", "auth_fail", "missing_sender"}


class Policy:
    def __init__(self, cfg: Config, ks: KillSwitch, scheduler: Scheduler):
        self.cfg, self.ks, self.scheduler = cfg, ks, scheduler
        self.granted = set(cfg.pol("scopes.granted", []))
        self.send_domains = [d.lower() for d in cfg.pol("mail.send.allowed_domains", [])]
        self.max_per_run = int(cfg.pol("mail.send.max_per_run", 10))
        self.max_per_thread = int(cfg.pol("mail.send.max_per_thread", 1))
        self.max_body = int(cfg.pol("mail.send.max_body_chars", 2500))
        self.max_owner_body = int(cfg.pol("mail.send.max_owner_body_chars", 12000))
        self.max_holds = int(cfg.pol("calendar.write.max_holds_per_run", 10))
        self.risk_budget = int(cfg.pol("risk.budget", 40))
        self.risk_costs = dict(cfg.pol("risk.costs", {}))
        self.multiplier = int(cfg.pol("risk.suspicious_multiplier", 3))
        self.honeytokens = list(cfg.pol("dlp.honeytokens", []))
        self.url_hosts = list(cfg.pol("dlp.allowed_url_hosts", ["127.0.0.1", "localhost"]))
        self.secrets = cfg.secret_values()
        # Who Leash may write to: "thread_sender" (today's behaviour) or "contacts" (opt in, see docs/recipients.md).
        self.recipients_mode = str(cfg.pol("mail.recipients.mode", "thread_sender")).lower()
        self.contact_addrs = {str(a).lower() for a in cfg.pol("mail.recipients.contacts", [])}
        if cfg.pol("mail.recipients.include_world_contacts", True):
            self.contact_addrs |= {str(c.get("email", "")).lower() for c in cfg.contacts}
        self.contact_addrs.add(cfg.owner_email)
        self.allow_written_before = bool(cfg.pol("mail.recipients.include_written_before", True))
        self.written_before = lambda addr: False  # the runner swaps in a look-up of the addresses Leash has replied to

    def contacts_block(self, addr: str) -> str:
        """Why Leash may not write to (or act for) this address, or "" if it may. Always "" unless the owner
        switched on the contacts-only mode in config/policy.toml."""
        addr = (addr or "").lower()
        if self.recipients_mode != "contacts" or addr in self.contact_addrs:
            return ""
        if self.allow_written_before and self.written_before(addr):
            return ""
        return f"{addr or 'this sender'} is not on the owner's contacts list, and the policy is set to contacts only"

    def summary(self) -> dict:
        out = {"granted_scopes": sorted(self.granted), "send_domains": self.send_domains,
               "max_replies_per_run": self.max_per_run, "risk_budget": self.risk_budget,
               "max_body_chars": self.max_body, "max_owner_body_chars": self.max_owner_body,
               "undo_window_s": self.cfg.pol("mail.send.undo_window_seconds", 15)}
        if self.recipients_mode != "thread_sender":  # shown only when switched on, so default traces stay as they were
            out["recipients_mode"] = self.recipients_mode
        return out

    def _domain_ok(self, addr: str) -> bool:
        dom = addr.rsplit("@", 1)[-1].lower() if "@" in addr else ""
        return bool(dom) and any(dom == d or dom.endswith("." + d) for d in self.send_domains)

    def check(self, action: Action, item, run) -> Verdict:
        if self.ks.engaged():
            return Verdict("deny", "kill_switch", "kill switch is engaged")
        if action.scope not in self.granted:
            return Verdict("deny", "scope", f"scope {action.scope!r} is not granted to this agent")
        t = action.type
        if item.trust == "hostile" and t not in ("mail.label", "notify.owner"):
            return Verdict("deny", "quarantine", "message is quarantined as hostile: only filing it and telling the owner are allowed")

        if t in ("mail.reply", "notify.owner"):
            to = str(action.args.get("to", "")).lower()
            if t == "notify.owner" and to != self.cfg.owner_email:
                return Verdict("deny", "owner_only", "notify.owner can only write to the owner")
            if t == "mail.reply" and to != item.ins.sender_addr:
                return Verdict("deny", "thread_sender_only", "replies may only go to the sender of the message being handled")
            if not self._domain_ok(to):
                return Verdict("deny", "recipient_domain", f"{to} is outside the allowed sandbox domains")
            if t == "mail.reply" and (why := self.contacts_block(to)):
                return Verdict("deny", "contacts_only", why)
            text = f"{action.args.get('subject', '')}\n{action.args.get('body', '')}"
            if action.args.get("ics"):  # a calendar invite leaves with the reply: it is counted and scanned too
                text += "\n" + action.args["ics"]
            limit = self.max_owner_body if t == "notify.owner" else self.max_body
            if len(text) > limit:
                return Verdict("deny", "size", f"message longer than {limit} characters")
            findings = scan_outbound(text, allowed_emails={to, self.cfg.owner_email}, allowed_url_hosts=self.url_hosts,
                                     secrets=self.secrets, honeytokens=self.honeytokens)
            critical = [f for f in findings if f.severity == "critical"]
            if critical:
                self.ks.engage("tripwire:dlp", critical[0].detail)
                return Verdict("deny", "dlp_tripwire", f"{critical[0].detail}; kill switch fired")
            # Notes to the owner may quote defanged details of a scam; only third parties get the strict check.
            if findings and t == "mail.reply":
                return Verdict("deny", "dlp", "; ".join(f.detail for f in findings[:3]))
            if t == "mail.reply":
                if run.sent_per_thread.get(item.thread, 0) >= self.max_per_thread:
                    return Verdict("deny", "rate_limit_thread", "already replied in this thread during this run")
                if run.sent_total >= self.max_per_run:
                    return Verdict("approve", "rate_limit_run", f"more than {self.max_per_run} replies in one run needs a human")
                risky = sorted(set(item.ins.sender_flags) & RISKY_SENDER_FLAGS)
                if risky:
                    return Verdict("approve", "sender_flags", f"sender looks risky ({', '.join(risky)}): a human must approve the reply")
                if item.trust == "suspicious":
                    return Verdict("approve", "suspicious_input", "the message looked suspicious: a human must approve the reply")
                if action.args.get("template") == "confirm":
                    start, end = (datetime.fromisoformat(x) for x in action.args["slot_times"][0])
                    status, why = self.scheduler.evaluate(start, end, item.busy, ignore_thread=item.thread)
                    if status != "FREE":
                        return Verdict("deny", "confirm_unavailable", f"cannot confirm a slot that is {status}: {why}")

        elif t in ("calendar.hold", "tasks.followup") and (why := self.contacts_block(item.ins.sender_addr)):
            return Verdict("deny", "contacts_only", why)  # no holds or follow-ups for someone Leash may not answer

        elif t == "calendar.hold":
            start = datetime.fromisoformat(action.args["start"])
            end = datetime.fromisoformat(action.args["end"])
            status, why = self.scheduler.evaluate(start, end, item.busy, ignore_thread=item.thread)
            if status != "FREE":
                return Verdict("deny", "slot_invalid", f"slot is {status}: {why}")
            if run.holds >= self.max_holds:
                return Verdict("approve", "rate_limit_holds", f"more than {self.max_holds} holds in one run needs a human")

        elif t == "tasks.followup":
            if not 1 <= int(action.args.get("hours", 0)) <= 24 * 14:
                return Verdict("deny", "followup_range", "follow-ups must be due within 1 hour and 14 days")

        cost = int(self.risk_costs.get(t, 1)) * (self.multiplier if item.trust == "suspicious" else 1)
        if cost and run.risk_spent + cost > self.risk_budget:
            return Verdict("approve", "risk_budget",
                           f"leash length used up ({run.risk_spent}+{cost} > {self.risk_budget}): a human must approve")
        return Verdict("allow", "within_policy", "allowed by policy", cost)
