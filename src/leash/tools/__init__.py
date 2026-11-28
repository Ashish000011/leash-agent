"""Tools: the only code that touches the sandbox mail and calendar servers.

The agent never calls these directly. Every call goes through the policy
check and the executor (src/leash/agent/executor.py).
"""

# Every action the planner may name, with the permission scope it needs and
# whether it can be undone. Anything not listed here does not exist.
TOOLS: dict[str, dict] = {
    "mail.label": {"scope": "mail.label", "irreversible": False,
                   "doc": "File the message into a folder (Scheduled, Proposed, Waiting, FYI, Newsletter, Suspicious, NeedsYou, Other)."},
    "calendar.hold": {"scope": "calendar.write", "irreversible": False,
                      "doc": "Put a tentative hold on the owner's calendar for one slot handle."},
    "tasks.followup": {"scope": "tasks.write", "irreversible": False,
                       "doc": "Create a follow-up task due in N hours (e.g. chase a reply)."},
    "mail.reply": {"scope": "mail.send", "irreversible": True,
                   "doc": "Reply in the same thread to a recipient handle, using a template (confirm, propose, clarify, decline)."},
    "notify.owner": {"scope": "mail.send", "irreversible": True,
                     "doc": "Send a short note to the owner (never to anyone else)."},
}
