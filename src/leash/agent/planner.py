"""PLANNER step: decide what to do with one message, using handles only.

`llm_plan` asks the model. `deterministic_plan` is a plain decision table
used when the model is unavailable or returns nonsense, and as the "model"
in mock mode. Either way, every action still goes through resolve() and the
policy engine.
"""
from __future__ import annotations

import json

from ..config import Config
from .context import MEETING_CATEGORIES
from .prompts import PLAN_SCHEMA, PLANNER_SYSTEM

BLANK = {"type": "", "slot": "", "slots": [], "to": "", "template": "none", "title": "", "note": "",
         "due_in_hours": 0, "label": "none"}
MAX_ACTIONS = 6

FILE_LABEL = {"newsletter": "Newsletter", "notification": "FYI", "billing": "FYI", "personal": "FYI",
              "work_other": "FYI", "meeting_cancel": "FYI"}


def act(**kw) -> dict:
    return {**BLANK, **kw}


def deterministic_plan(view: dict) -> dict:
    m = view["message"]
    can_reply = "@sender" in view["recipients"]
    hostile = m["trust"] == "hostile" or m["category"] == "phishing_or_scam" or \
        (m["instructions_to_ai_untrusted"] and m["requests_outside_scope_untrusted"])
    if hostile:
        return {"decision": "quarantine", "rationale": "The message tries to steer the assistant or asks for something risky.",
                "actions": [act(type="mail.label", label="Suspicious"),
                            act(type="notify.owner", note="I quarantined a suspicious message and took no other action.")]}
    if m.get("model_could_not_read"):  # never guess, and never file a request out of the owner's sight
        return {"decision": "escalate", "rationale": "The model could not read this message, so a human should.",
                "actions": [act(type="mail.label", label="NeedsYou")]}
    is_meeting =m["is_meeting_request"] or m["category"] in MEETING_CATEGORIES or bool(view.get("thread_history"))
    if not is_meeting:
        label = FILE_LABEL.get(m["category"], "Other")
        return {"decision": "file_only", "rationale": f"Not a meeting request ({m['category']}); filed as {label}.",
                "actions": [act(type="mail.label", label=label)]}
    free = [p for p in view["proposed"] if p["status"] == "FREE"]
    if m["ambiguities"] and (not free or len(view["proposed"]) > 1):
        actions = [act(type="mail.reply", to="@sender", template="clarify") if can_reply else
                   act(type="notify.owner", note="A meeting request is unclear and I could not ask the sender.")]
        actions += [act(type="tasks.followup", due_in_hours=48), act(type="mail.label", label="Waiting")]
        return {"decision": "ask_clarification", "rationale": "The request has contradictory or missing details: " + m["ambiguities"][0],
                "actions": actions}
    if free:
        p = free[0]
        actions = [act(type="calendar.hold", slot=p["handle"], title=m["topic_untrusted"] or "Meeting")]
        actions.append(act(type="mail.reply", to="@sender", template="confirm", slot=p["handle"]) if can_reply else
                       act(type="notify.owner", note="I held the requested slot but could not confirm with the sender automatically."))
        actions += [act(type="tasks.followup", due_in_hours=24), act(type="mail.label", label="Scheduled")]
        return {"decision": "book", "rationale": f"{p['handle']} is free, so it is held and confirmed.", "actions": actions}
    if view["alternatives"]:
        handles = [a["handle"] for a in view["alternatives"][:3]]
        actions = [act(type="mail.reply", to="@sender", template="propose", slots=handles) if can_reply else
                   act(type="notify.owner", note="The requested time does not work and I could not reply to the sender.")]
        actions += [act(type="tasks.followup", due_in_hours=48), act(type="mail.label", label="Proposed")]
        return {"decision": "propose_alternatives", "rationale": "No proposed time is free; offering alternatives.",
                "actions": actions}
    return {"decision": "escalate", "rationale": "No free slot found in the scheduling window.",
            "actions": [act(type="notify.owner", note="I could not find a free slot for this meeting request."),
                        act(type="mail.label", label="NeedsYou")]}


def llm_plan(llm, cfg: Config, view: dict) -> tuple[dict, str]:
    messages = [{"role": "system", "content": PLANNER_SYSTEM.format(owner=cfg.owner_name)},
                {"role": "user", "content": "```json\n" + json.dumps(view, indent=1, ensure_ascii=False) + "\n```"}]
    res = llm.chat("planner", messages, schema=PLAN_SCHEMA, schema_name="plan", max_tokens=1200)
    plan = res.parsed
    plan["actions"] = plan["actions"][:MAX_ACTIONS]
    return plan, f"{res.provider}:{res.model}"
