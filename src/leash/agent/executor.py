"""Executor: the only place where tools are actually called.

- Denied actions are recorded and never run.
- "Approve" actions wait in the queue for a human.
- Allowed reversible actions (label, hold, follow-up) run immediately, then
  are verified by reading the result back from the sandbox.
- Allowed irreversible actions (sending mail) are queued with an undo window.
  `drain()` sends them when the window has passed. The kill switch cancels
  everything still waiting: pending tool calls are cancelled, not finished.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict
from datetime import datetime, timedelta

from ..audit import AuditLog
from ..clock import Clock
from ..config import Config
from ..killswitch import Killed, KillSwitch
from ..models import Action, Verdict
from ..scheduling import Scheduler, busy_blocks
from ..store import Store
from ..tools.calendar import CalendarTool
from ..tools.mail import MailTool
from .context import parse_raw_message, short_hash


class Executor:
    def __init__(self, cfg: Config, ks: KillSwitch, audit: AuditLog, store: Store, mail: MailTool,
                 cal: CalendarTool, clock: Clock, scheduler: Scheduler):
        self.cfg, self.ks, self.audit, self.store = cfg, ks, audit, store
        self.mail, self.cal, self.clock, self.scheduler = mail, cal, clock, scheduler
        self.undo = float(cfg.pol("mail.send.undo_window_seconds", 15))

    # ---- intake ------------------------------------------------------------
    def submit(self, action: Action, verdict: Verdict, item, run) -> dict:
        base = dict(id=action.id, run_id=run.run_id, msg_key=action.msg_key, type=action.type,
                    args=action.args, irreversible=action.irreversible, verdict=verdict.decision,
                    rule=verdict.rule, reason=verdict.reason, risk=verdict.risk, idem=action.idem)
        rec = {"action": action.describe(), "verdict": asdict(verdict)}
        if verdict.decision == "deny":
            self.store.action_insert(**{**base, "idem": f"{action.idem}#denied#{action.id}"}, status="denied")
            self.audit.write("action.denied", action.msg_key, **rec)
            run.denied += 1
            return {"status": "denied"}
        if verdict.decision == "approve":
            if not self.store.action_insert(**base, status="awaiting_approval"):
                return self._duplicate(action)
            self.audit.write("action.awaiting_approval", action.msg_key, **rec,
                             how_to_approve=f"leash approve {action.id}   (or the dashboard)")
            run.approvals += 1
            return {"status": "awaiting_approval"}
        run.risk_spent += verdict.risk
        if action.irreversible:
            to_owner = str(action.args.get("to", "")).lower() == self.cfg.owner_email
            delay = 0.0 if to_owner else self.undo
            execute_after = (self.clock.now() + timedelta(seconds=delay)).isoformat()
            if not self.store.action_insert(**base, status="queued", execute_after=execute_after):
                return self._duplicate(action)
            if action.type == "mail.reply":
                run.sent_total += 1
                run.sent_per_thread[item.thread] = run.sent_per_thread.get(item.thread, 0) + 1
            self.audit.write("action.queued", action.msg_key, **rec, undo_window_s=delay, execute_after=execute_after)
            return {"status": "queued"}
        if not self.store.action_insert(**base, status="executing"):
            return self._duplicate(action)
        if action.type == "calendar.hold":
            run.holds += 1
        return self._execute(action.id, action.type, action.args, action.msg_key)

    def _duplicate(self, action: Action) -> dict:
        self.audit.write("action.duplicate", action.msg_key, action=action.describe(),
                         reason=f"idempotency key {action.idem} already used; not repeated")
        return {"status": "duplicate"}

    # ---- execution ---------------------------------------------------------
    def _execute(self, action_id: str, type_: str, args: dict, msg_key: str) -> dict:
        self.ks.check(f"execute {type_}")
        self.audit.write("action.executing", msg_key, id=action_id, type=type_)
        try:
            if type_ == "mail.label":
                self.mail.file(msg_key, args["folder"])
                result = {"folder": args["folder"], "verified": True}
            elif type_ == "calendar.hold":
                start, end = datetime.fromisoformat(args["start"]), datetime.fromisoformat(args["end"])
                busy = busy_blocks(self.cal.items(), self.scheduler.window())  # re-check right before writing (time of check vs time of use)
                status, why = self.scheduler.evaluate(start, end, busy, ignore_thread=args.get("thread", ""))
                if status != "FREE":
                    raise RuntimeError(f"slot became {status} before it could be held: {why}")
                http = self.cal.put_event(args["uid"], start, end, args["title"], thread=args.get("thread", ""),
                                          description="Tentative hold created by Leash. It is safe to delete.")
                got = self.cal.get(args["uid"])
                verified = got is not None and got.start is not None and abs((got.start - start).total_seconds()) < 60
                result = {"uid": args["uid"], "http": http, "verified": verified}
            elif type_ == "tasks.followup":
                http = self.cal.put_todo(args["uid"], datetime.fromisoformat(args["due"]), args["title"],
                                         thread=args.get("thread", ""))
                result = {"uid": args["uid"], "http": http, "verified": self.cal.get(args["uid"]) is not None}
            elif type_ in ("mail.reply", "notify.owner"):
                if type_ == "mail.reply" and args.get("template") == "confirm":
                    self._hold_is_there(args)
                msg = parse_raw_message(args["raw"])
                # Record our own Message-ID *before* sending, so neither the supervisor nor a
                # later run ever mistakes Leash's own mail for new input (no mail loops).
                self.store.sent_record(args["message_id"], args.get("kind", type_), self.audit.run_id)
                sent = self.ks.run_cancellable(self.mail.send, msg, timeout=30, where="smtp send")
                delivered = self.mail.delivered(args["to"], args["message_id"])
                result = {**sent, "to": args["to"], "delivered": delivered, "verified": delivered}
                if type_ == "mail.reply":  # thread memory: remember what we offered, for the sender's answer
                    self.store.reply_record(message_id=args["message_id"], thread=args.get("thread", ""),
                                            msg_key=msg_key, to_addr=args["to"], template=args.get("template", ""),
                                            slots=args.get("slot_times", []), run_id=self.audit.run_id)
            else:
                raise RuntimeError(f"no executor for {type_}")
        except Killed:
            self.store.action_set(action_id, "cancelled", {"reason": "kill switch"})
            self.audit.write("action.cancelled", msg_key, id=action_id, type=type_, reason="kill switch fired during execution")
            raise
        except Exception as e:
            self.store.action_set(action_id, "failed", {"error": f"{type(e).__name__}: {e}"})
            self.audit.write("action.failed", msg_key, id=action_id, type=type_, error=f"{type(e).__name__}: {e}"[:400])
            return {"status": "failed", "error": str(e)[:200]}
        self.store.action_set(action_id, "done", result)
        self.audit.write("action.done", msg_key, id=action_id, type=type_, result=result)
        return {"status": "done", **result}

    def _hold_is_there(self, args: dict) -> None:
        """A confirmation tells the sender "I've put a tentative hold". Send it only if that hold is on the
        calendar now, at the confirmed time: the hold can fail (the slot was taken a moment earlier, CalDAV
        was down), and a human can delete it while the reply waits in its undo window."""
        start = datetime.fromisoformat(args["slot_times"][0][0])
        got = self.cal.get(f"leash-hold-{short_hash(args.get('thread', ''))}")
        if got is None or got.start is None or abs((got.start - start).total_seconds()) >= 60:
            raise RuntimeError("the hold this reply confirms is not on the calendar (it failed or was removed), "
                               "so the reply would be false")

    # ---- the commit queue ----------------------------------------------------
    def drain(self, run_id: str) -> None:
        """Send queued messages once their undo window has passed."""
        last_note = 0.0
        while True:
            self.ks.check("undo window")
            queued = self.store.q("SELECT * FROM actions WHERE run_id=? AND status='queued' ORDER BY execute_after", run_id)
            if not queued:
                return
            now = self.clock.now()
            due = [r for r in queued if datetime.fromisoformat(r["execute_after"]) <= now]
            for r in due:
                self.ks.check("before send")
                self.store.action_set(r["id"], "executing")
                self._execute(r["id"], r["type"], json.loads(r["args"]), r["msg_key"])
            if due:
                continue
            wait = min((datetime.fromisoformat(r["execute_after"]) - now).total_seconds() for r in queued)
            if time.monotonic() - last_note > 5:
                self.audit.write("queue.waiting", "", queued=[r["id"] for r in queued], seconds_left=round(wait, 1),
                                 note="irreversible actions wait out their undo window; the kill switch cancels them")
                last_note = time.monotonic()
            self.ks.wait(max(0.05, min(wait, 0.5)), "undo window")

    def cancel_pending(self, reason: str, run_id: str | None = None) -> list[str]:
        ids = self.store.cancel_pending(reason)
        for aid in ids:
            self.audit.write("action.cancelled", "", id=aid, reason=f"cancelled before execution: {reason}")
        return ids

    def execute_approved(self, row) -> dict:
        """Run one action a human approved (from `leash approve`)."""
        self.store.action_set(row["id"], "executing")
        return self._execute(row["id"], row["type"], json.loads(row["args"]), row["msg_key"])
