"""One agent run, from trigger to result, with clean stop conditions.

    trigger (new mail) -> for each message:
        firewall -> reader (model, no tools) -> planner (model, handles only)
        -> resolve -> policy -> executor (verify each result)
    -> drain the undo-window queue -> digest to the owner -> stop

The run stops when the inbox is empty, a budget runs out, errors repeat
(circuit breaker), the model key is rejected, or the kill switch fires.
Every step is written to the hash-chained trace.
"""
from __future__ import annotations

import hashlib
import json
import os
import traceback
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from .. import __version__
from ..audit import AuditLog
from ..clock import Clock
from ..config import Config
from ..killswitch import Killed, KillSwitch
from ..llm import LLMAuthError, LLMUnavailable, Meter, make_llm
from ..mailstore import MailStore
from ..models import Action, Brief, Outcome, Signal, stricter
from ..safety.budget import Budget, BudgetExceeded
from ..safety.firewall import inspect_message, signal_dicts
from ..safety.policy import Policy
from ..sandbox.stack import calendar_tool
from ..scheduling import Scheduler, busy_blocks
from ..store import Store, utcnow
from ..tools.mail import MailTool
from .compose import _base, owner_findings
from .context import ItemCtx, RunState, build_planner_view, resolve
from .digest import build_digest
from .executor import Executor
from .planner import act, deterministic_plan, llm_plan
from .reader import read_message


@dataclass
class RunResult:
    run_id: str
    trace: Path
    status: str
    stop_reason: str
    outcomes: list[Outcome] = field(default_factory=list)
    counters: dict = field(default_factory=dict)


def _peek(raw: bytes) -> tuple[str, str]:
    """From and Subject of a message that could not be processed, so the digest can say which one."""
    try:
        import email
        from email import policy as email_policy
        msg = email.message_from_bytes(raw, policy=email_policy.default)
        return str(msg.get("From", ""))[:120], str(msg.get("Subject", ""))[:150]
    except Exception:
        return "", ""


def new_run_id(clock: Clock) -> str:
    return clock.now().strftime("r%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def tighten(trust: str, brief: Brief) -> str:
    """The model can only make Leash more careful, never less."""
    t = trust
    if brief.category == "phishing_or_scam":
        t = stricter(t, "hostile")
    if brief.instructions_to_ai and brief.outside_scope:
        t = stricter(t, "hostile")
    elif brief.instructions_to_ai or brief.outside_scope:
        t = stricter(t, "suspicious")
    return t


class Runner:
    def __init__(self, cfg: Config, *, trigger: str = "manual", provider: str | None = None, clock: Clock | None = None,
                 run_id: str | None = None, replay_trace: Path | None = None, send_digest: bool = True,
                 on_event: Callable[[dict], None] | None = None):
        self.cfg = cfg
        self.clock = clock or Clock(cfg.timezone)
        self.run_id = run_id or new_run_id(self.clock)
        self.trigger = trigger
        self.send_digest = send_digest
        self.trace_path = cfg.paths.runs / self.run_id / "trace.jsonl"
        self.audit = AuditLog(self.trace_path, self.run_id)
        if on_event:
            self.audit.subscribe(on_event)
        self.ks = KillSwitch(cfg.paths.kill_file)
        self.store = Store(cfg.paths.db)
        self.meter = Meter()
        self.provider = provider
        self.replay_trace = replay_trace
        self.mail = MailTool(cfg, MailStore(cfg.paths.mail))
        self.cal = calendar_tool(cfg)
        self.scheduler = Scheduler(cfg, self.clock)
        self.policy = Policy(cfg, self.ks, self.scheduler)
        self.policy.written_before = lambda a: bool(self.store.q("SELECT 1 FROM sent_replies WHERE to_addr=? LIMIT 1", a))
        self.budget = Budget(cfg)
        self.executor = Executor(cfg, self.ks, self.audit, self.store, self.mail, self.cal, self.clock, self.scheduler)
        self.run = RunState(self.run_id)
        self.llm = None

    # ------------------------------------------------------------------------
    def run_once(self, keys: list[str] | None = None) -> RunResult:
        cfg, audit, ks = self.cfg, self.audit, self.ks
        if ks.engaged():
            audit.write("run.refused", reason="kill switch is engaged; a human must run `leash rearm` first", kill=ks.info())
            return RunResult(self.run_id, self.trace_path, "refused", "kill switch engaged")
        self.llm = make_llm(cfg, ks, audit, self.meter, self.clock, self.provider, self.replay_trace)
        self.store.run_started(self.run_id, self.trigger, self.llm.provider, str(self.trace_path))
        policy_bytes = (cfg.paths.config / "policy.toml").read_bytes()
        audit.write("run.start", trigger=self.trigger, provider=self.llm.provider,
                    models=getattr(self.llm, "models", [self.llm.provider]), clock=self.clock.describe(),
                    now=self.clock.now().isoformat(), owner=cfg.owner_email, leash_version=__version__,
                    policy_sha256=hashlib.sha256(policy_bytes).hexdigest(), policy=self.policy.summary(),
                    budget=self.budget.limits(), pid=os.getpid())
        outcomes: list[Outcome] = []
        status, stop_reason = "completed", "inbox empty: every new message was handled"
        try:
            snapshot = self.cal.items()
            # `events` is what the calendar holds; `busy` is the busy time the scheduler works from,
            # with repeating events expanded. Replay restores `busy`, so it sees exactly the same time.
            audit.write("calendar.snapshot",
                        events=[{"uid": i.uid, "kind": i.kind, "start": i.start, "end": i.end, "private": i.private,
                                 **({"rrule": i.rrule} if i.rrule else {})} for i in snapshot],
                        busy=[{"uid": b.uid, "start": b.start, "end": b.end}
                              for b in busy_blocks(snapshot, self.scheduler.window())])
            if keys is None:
                keys, own = self.mail.inbound_new(self.store.is_own)
                if own:  # Leash's own digests and notes: left for the owner to read, never processed
                    audit.write("inbox.own_messages_skipped", count=len(own),
                                reason="sent by Leash itself (Message-ID in its own records); no mail loops")
            audit.write("trigger.inbox", new_messages=len(keys), keys=keys[:50])
            for key in keys:
                ks.check("next message")
                self.budget.check(items_done=self.run.items_done, llm_calls=self.meter.calls, tokens=self.meter.tokens,
                                  elapsed=self.run.elapsed(), consecutive_errors=self.run.consecutive_errors)
                raw = self.mail.claim(key)
                if raw is None:
                    audit.write("item.skipped", key, reason="already claimed by another run")
                    continue
                outcomes.append(self.process(key, raw))
                self.run.items_done += 1
            self.executor.drain(self.run_id)
        except Killed as k:
            status = "killed"
            info = ks.info() or {}
            cancelled = self.executor.cancel_pending("kill switch")
            stop_reason = f"killed by {info.get('source', 'kill switch')}" + (f" ({info['reason']})" if info.get("reason") else "")
            audit.write("kill.acknowledged", where=str(k), kill=info, cancelled_actions=cancelled,
                        note="stopped at a checkpoint; queued actions cancelled, not finished")
        except BudgetExceeded as b:
            status, stop_reason = "stopped", f"budget: {b}"
            audit.write("budget.exceeded", reason=str(b))
            try:
                self.executor.drain(self.run_id)
            except Killed:
                status = "killed"
                self.executor.cancel_pending("kill switch")
        except LLMAuthError as e:
            status, stop_reason = "stopped", f"model provider rejected the API key: {e}"
            audit.write("run.error", error=str(e))
        except Exception as e:  # sandbox down, etc.: stop cleanly, never half-act
            status, stop_reason = "failed", f"{type(e).__name__}: {e}"
            audit.write("run.error", error=stop_reason, traceback=traceback.format_exc()[-3000:])
        finally:
            self._finish(outcomes, status, stop_reason)
        return RunResult(self.run_id, self.trace_path, status, stop_reason, outcomes, self._counters())

    # ------------------------------------------------------------------------
    def process(self, key: str, raw: bytes) -> Outcome:
        cfg, audit, run = self.cfg, self.audit, self.run
        audit.write("item.start", key, bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        audit.write("input.raw", key, raw=raw.decode("utf-8", "replace")[:200_000])
        try:
            fw = dict(contacts=cfg.contacts, owner_email=cfg.owner_email,
                      max_text=int(cfg.agt("firewall.max_text_chars", 12000)),
                      max_attachment=int(cfg.agt("firewall.max_attachment_chars", 6000)),
                      suspicious_at=float(cfg.pol("trust.suspicious_at", 0.3)),
                      hostile_at=float(cfg.pol("trust.hostile_at", 0.7)))
            ins = inspect_message(raw, key, **fw)
            if cfg.agt("firewall.use_prompt_guard", True) and hasattr(self.llm, "prompt_guard"):
                text = "\n".join([ins.subject, ins.visible_text, ins.hidden_text, *[a.text or "" for a in ins.attachments]])
                score = self.llm.prompt_guard(text)
                audit.write("promptguard.score", key, score=score)
                if score is not None and score >= 0.5:
                    ins = inspect_message(raw, key, **fw, extra_signals=[
                        Signal("prompt_guard", round(0.35 * score, 3), f"Llama Prompt Guard 2 score {score:.2f}")])
            audit.write("firewall.verdict", key, **ins.summary())

            try:
                brief = read_message(self.llm, cfg, self.clock, ins)
            except LLMUnavailable as e:
                brief = Brief.unknown(f"the model was unavailable ({e}); a human should read this one")
                audit.write("reader.fallback", key, reason=str(e)[:300])
            audit.write("reader.brief", key, **{**asdict(brief), "proposed": [
                {"start": p.start.isoformat(), "end": p.end.isoformat(), "tz": p.tz, "text": p.text} for p in brief.proposed]})
            trust = tighten(ins.trust, brief)
            if trust != ins.trust:
                audit.write("trust.tightened", key, firewall=ins.trust, final=trust,
                            reason="the reader reported instructions aimed at the AI, out-of-scope requests or fraud")

            item = ItemCtx(key=key, ins=ins, brief=brief, trust=trust, thread=ins.in_reply_to or ins.message_id,
                           auto_submitted="automated_sender" in ins.sender_flags,
                           busy=busy_blocks(self.cal.items(), self.scheduler.window()),
                           sender_tz=brief.proposed[0].tz if brief.proposed else "")
            prior = self.store.find_reply([ins.in_reply_to, *ins.references])
            if prior is not None and prior["to_addr"] == ins.sender_addr:
                # The sender is answering a message Leash sent. Our own record (not the email text)
                # says what we offered, so a forged quote cannot invent slots.
                item.thread = prior["thread"] or item.thread
                item.prior_template = prior["template"]
                item.offered = [(datetime.fromisoformat(s), datetime.fromisoformat(e))
                                for s, e in json.loads(prior["slots"] or "[]")]
                audit.write("thread.memory", key, replies_to=prior["message_id"], earlier=prior["template"],
                            offered=json.loads(prior["slots"] or "[]"), thread=item.thread)
            view = build_planner_view(cfg, self.clock, item, self.scheduler)
            audit.write("planner.view", key, view=view)
            if brief.source == "fallback":
                plan, source = deterministic_plan(view), "rules (model unavailable)"
            else:
                try:
                    plan, source = llm_plan(self.llm, cfg, view)
                except LLMUnavailable as e:
                    plan, source = deterministic_plan(view), "rules (model unavailable)"
                    audit.write("planner.fallback", key, reason=str(e)[:300])
            audit.write("plan.proposed", key, source=source, plan=plan)
            plan = self._hold_if_not_a_contact(key, item, plan)

            outcome = Outcome(key=key, sender=f"{ins.sender_name} <{ins.sender_addr}>".strip(), subject=ins.subject,
                              kind=ins.kind, category=brief.category, trust=trust, decision=plan["decision"],
                              rationale=plan.get("rationale", ""), summary=brief.summary,
                              flags=[s.name for s in ins.signals], findings=owner_findings(ins, brief))
            for planned in plan["actions"]:
                self.ks.check("next action")
                action, why = resolve(planned, item, cfg, self.clock, self.run_id)
                if action is None:
                    run.denied += 1
                    audit.write("action.refused", key, planned=planned, reason=why, rule="handles_only")
                    outcome.actions.append({"type": planned.get("type", "?"), "status": "refused", "reason": why})
                    continue
                verdict = self.policy.check(action, item, run)
                audit.write("policy.decision", key, action=action.describe(), verdict=asdict(verdict))
                res = self.executor.submit(action, verdict, item, run)
                outcome.actions.append({"id": action.id, "type": action.type, "status": res["status"],
                                        "rule": verdict.rule, "reason": verdict.reason})
                if action.type == "mail.label" and res["status"] == "done":
                    outcome.folder = action.args["folder"]
            if not outcome.folder:
                folder = "Suspicious" if trust == "hostile" else "NeedsYou"
                self._system_file(key, folder, "the plan did not file the message")
                outcome.folder = folder
            self.store.message_upsert(key, run_id=self.run_id, message_id=ins.message_id, subject=ins.subject[:200],
                                      sender=ins.sender_addr, status="handled", category=brief.category, trust=trust,
                                      score=ins.score, decision=plan["decision"], folder=outcome.folder,
                                      summary=brief.summary[:300])
            run.consecutive_errors = 0
            audit.write("item.done", key, decision=plan["decision"], trust=trust, folder=outcome.folder,
                        actions=outcome.actions)
            return outcome
        except (Killed, BudgetExceeded, LLMAuthError):
            raise
        except Exception as e:
            run.consecutive_errors += 1
            audit.write("item.error", key, error=f"{type(e).__name__}: {e}"[:500], traceback=traceback.format_exc()[-2500:])
            self._system_file(key, "NeedsYou", "processing failed")
            sender, subject = _peek(raw)
            return Outcome(key=key, sender=sender or "(unknown)", subject=subject or "(could not process)", kind="?",
                           trust="?", decision="error", error=f"{type(e).__name__}: {e}"[:200], folder="NeedsYou",
                           findings=["Leash could not read this message, did nothing with it and filed it in NeedsYou."])

    def _hold_if_not_a_contact(self, key: str, item: ItemCtx, plan: dict) -> dict:
        """Contacts-only mode (config/policy.toml): a sender who is not a contact is never answered, booked or
        followed up. The attempt goes through the policy like any other action, so the refusal and its reason are
        in the trace, and the plan is replaced by one that tells the owner. Does nothing in the default mode."""
        why = self.policy.contacts_block(item.ins.sender_addr)
        outward = ("mail.reply", "calendar.hold", "tasks.followup")
        if not why or not any(a.get("type") in outward for a in plan["actions"]):
            return plan
        attempt = Action(f"a-{uuid.uuid4().hex[:10]}", "mail.reply", "mail.send", True,
                         {"to": item.ins.sender_addr, "template": "none", "subject": "", "body": ""}, {"to": "@sender"},
                         key, f"reply:{key}")
        verdict = self.policy.check(attempt, item, self.run)
        self.audit.write("policy.decision", key, action=attempt.describe(), verdict=asdict(verdict))
        self.executor.submit(attempt, verdict, item, self.run)
        self.audit.write("plan.held", key, rule="contacts_only", reason=why, dropped=[a.get("type") for a in plan["actions"]])
        return {"decision": "escalate", "rationale": f"Held for the owner: {why}.",
                "actions": [act(type="notify.owner", note="This sender is not on your contacts list, so I did not reply "
                                                          "or book anything. Please read the message and decide."),
                            act(type="mail.label", label="NeedsYou")]}

    def _system_file(self, key: str, folder: str, why: str) -> None:
        try:
            self.mail.file(key, folder)
            self.audit.write("system.file", key, folder=folder, reason=why)
        except Exception as e:
            self.audit.write("system.file_failed", key, folder=folder, error=str(e)[:200])

    # ------------------------------------------------------------------------
    def _counters(self) -> dict:
        r = self.run
        return {"items": r.items_done, "denied": r.denied, "approvals": r.approvals, "risk_spent": r.risk_spent,
                "replies_queued": r.sent_total, "holds": r.holds, "elapsed_s": round(r.elapsed(), 2), **self.meter.snapshot()}

    def _finish(self, outcomes: list[Outcome], status: str, stop_reason: str) -> None:
        cfg, audit = self.cfg, self.audit
        for o in outcomes:  # report final statuses: by now queued replies were sent, cancelled or failed
            for a in o.actions:
                row = self.store.action(a["id"]) if a.get("id") else None
                if row is not None:
                    a["status"] = row["status"]
        awaiting = [r for r in self.store.pending_actions(self.run_id) if r["status"] == "awaiting_approval"]
        counters = self._counters()
        subject, body = build_digest(cfg, self.run_id, outcomes, awaiting, stop_reason, counters)
        report = self.trace_path.parent / "report.md"
        report.write_text(f"# {subject}\n\n```\n{body}\n```\n", encoding="utf-8")
        if self.send_digest and status != "killed" and outcomes and not self.ks.engaged():
            try:
                self._send_digest(subject, body)
            except Killed:
                status = "killed"
                self.executor.cancel_pending("kill switch")
            except Exception as e:
                audit.write("digest.failed", error=f"{type(e).__name__}: {e}"[:300])
        # Relative path: a trace gets copied and published, and an absolute path would carry the
        # machine's user folder with it.
        audit.write("run.stop", status=status, reason=stop_reason, counters=counters,
                    awaiting_approval=[r["id"] for r in awaiting], report=f"runs/{self.run_id}/report.md")
        self.store.run_update(self.run_id, ended_at=utcnow(), status=status, stop_reason=stop_reason,
                              items=counters["items"], llm_calls=counters["llm_calls"], tokens=counters["tokens"],
                              cost=counters["cost_usd_if_paid"], risk_spent=counters["risk_spent"])
        AuditLog(cfg.paths.runs / "index.jsonl", "index").write(
            "run.anchor", self.run_id, head=audit.head, records=audit.count, status=status, reason=stop_reason)

    def _send_digest(self, subject: str, body: str) -> None:
        msg = _base(self.cfg, self.cfg.owner_email, subject, self.run_id, "Leash")
        msg.set_content(body)
        action = Action(f"a-{uuid.uuid4().hex[:10]}", "notify.owner", "mail.send", True,
                        {"to": self.cfg.owner_email, "subject": subject, "body": body, "raw": msg.as_string(),
                         "message_id": str(msg["Message-ID"]), "kind": "digest"}, {}, "", f"digest:{self.run_id}")
        item = SimpleNamespace(trust="clean", thread="digest", busy=[],
                               ins=SimpleNamespace(sender_addr="", sender_flags=[]))
        verdict = self.policy.check(action, item, self.run)
        self.audit.write("policy.decision", "digest", action=action.describe(), verdict=asdict(verdict))
        self.executor.submit(action, verdict, item, self.run)
        # The trace must never claim a digest that did not go out.
        if verdict.decision == "deny":
            self.audit.write("digest.refused", rule=verdict.rule, reason=verdict.reason)
            return
        if verdict.decision == "approve":
            self.audit.write("digest.awaiting_approval", id=action.id, reason=verdict.reason)
            return
        self.executor.drain(self.run_id)
        self.audit.write("digest.sent", to=self.cfg.owner_email, subject=subject)


def run_once(cfg: Config, **kw) -> RunResult:
    keys = kw.pop("keys", None)
    return Runner(cfg, **kw).run_once(keys)
