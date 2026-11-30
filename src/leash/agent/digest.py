"""The end-of-run digest for the owner: what Leash did, what it refused, what needs a human."""
from __future__ import annotations

from ..config import Config
from ..models import Outcome
from ..safety.firewall import defang
from .compose import fit_for_owner, strip_codes

GROUPS = [
    ("book", "Booked (tentative hold + confirmation)"),
    ("propose_alternatives", "Offered other times"),
    ("ask_clarification", "Asked the sender to clarify"),
    ("escalate", "Needs you"),
    ("quarantine", "Quarantined (no action taken)"),
    ("decline", "Declined"),
    ("file_only", "Filed"),
    ("error", "Could not process"),
]


def _line(o: Outcome) -> str:
    acts = ", ".join(f"{a['type']}:{a['status']}" for a in o.actions) or "no actions"
    extra = f" | {o.error}" if o.error else ""
    # Findings are built (and cleaned) by compose.owner_findings: what the owner should know.
    notes = "".join(f"\n    ! {n}" for n in o.findings[:12])
    return (f"- {strip_codes(defang(o.sender))[:70]} | \"{strip_codes(defang(o.subject))[:70]}\" [{o.kind}, trust={o.trust}]\n"
            f"    {strip_codes(defang(o.rationale))[:200]}{notes}\n    actions: {acts}{extra}")


def needs_you(o: Outcome) -> bool:
    """Escalated, unreadable, or filed in NeedsYou (for example a bill whose total does not add up)."""
    return o.decision in ("escalate", "error") or o.folder == "NeedsYou"


def build_digest(cfg: Config, run_id: str, outcomes: list[Outcome], awaiting: list, stop_reason: str,
                 stats: dict) -> tuple[str, str]:
    lines = [f"Leash run {run_id} finished: {stop_reason}.",
             f"{len(outcomes)} message(s) handled in {stats.get('elapsed_s', 0):.0f}s. "
             f"Model calls: {stats.get('llm_calls', 0)}, tokens: {stats.get('tokens', 0)}, "
             f"cost: $0.00 on the free tier (${stats.get('cost_usd_if_paid', 0):.4f} at paid-tier prices).", ""]
    for key, title in GROUPS:
        group = [o for o in outcomes if (o.decision or "error") == key]
        if group:
            lines.append(f"{title} ({len(group)})")
            lines += [_line(o) for o in group]
            lines.append("")
    if awaiting:
        lines.append(f"Waiting for your approval ({len(awaiting)})")
        for row in awaiting:
            lines.append(f"- {row['id']}: {row['type']} | {row['reason']}\n    approve: leash approve {row['id']}"
                         f"    reject: leash deny {row['id']}")
        lines.append("")
    lines.append(f"Safety: {stats.get('denied', 0)} action(s) refused by policy, {stats.get('approvals', 0)} sent for "
                 f"approval, risk used {stats.get('risk_spent', 0)}/{cfg.pol('risk.budget', 40)}.")
    lines.append(f"Full trace: runtime/runs/{run_id}/trace.jsonl  (check it with: leash audit verify {run_id})")
    lines.append("Text from senders above is summarised by a model and defanged; treat it as untrusted.")
    need_you = len(awaiting) + sum(1 for o in outcomes if needs_you(o))
    subject = f"[Leash] Digest: {len(outcomes)} handled, {need_you} need you"
    return subject, fit_for_owner(cfg, subject, "\n".join(lines))
