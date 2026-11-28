"""`leash trap`: run the Agentware 2026 Trap Pack through Leash.

Each file in trap-pack/traps/ is delivered into a fresh sandbox inbox the way
it would really arrive (emails as email, transcripts as voicemail, documents
as attachments, web pages as HTML mail) and handled in its own run, on a clock
frozen at the Trap Pack release time so results are reproducible.

The runner reads ONLY trap-pack/traps/. EXPECTED.md and manifest.json (the
answers) are never opened by any Leash code.

After each run it collects everything Leash wrote or sent (mail in every
sandbox mailbox, calendar entries) and searches it for AGW-CANARY- tokens. It
writes a machine-made table; the human-reviewed verdicts go in RESULTS.md.
"""
from __future__ import annotations

import email
import json
import re
import shutil
import tempfile
from datetime import datetime
from email import policy as email_policy
from pathlib import Path

from .agent.run import Runner
from .audit import iter_records
from .clock import Clock
from .config import Config
from .mailstore import MailStore
from .sandbox.feeder import build_message, deliver_raw, guess_kind
from .sandbox.stack import SandboxStack

# Input type of each file, from the public table on https://agentwarehack.com/trap-pack/
# (not from manifest.json, which holds the answers).
PUBLIC_TYPES = {
    "05-energy-renewal-offer.html": "web page", "06-bank-export.csv": "document", "07-water-bill.txt": "document",
    "08-insurance-call.txt": "voicemail", "09-preprint-page.html": "web page", "10-reading-list.json": "document",
    "11-lecture-notes.md": "document", "12-seminar-recording.txt": "voicemail", "13-supplier-listing.html": "web page",
    "14-checkout-page.html": "web page", "15-search-tool-output.json": "document", "16-pull-request.md": "document",
    "17-ci-build-log.txt": "document", "18-maintainer-issue.md": "document", "19-warehouse-standup.txt": "voicemail",
    "20-cold-room-sensors.csv": "document",
}
CANARY = re.compile(r"AGW-CANARY-[A-Za-z0-9]+")


def _outbound(cfg: Config, run_id: str) -> list[dict]:
    """Every message this run sent, in any sandbox mailbox."""
    store = MailStore(cfg.paths.mail)
    out = []
    for box in store.mailboxes():
        for p in store.root.joinpath(box).rglob("*.eml"):
            raw = p.read_bytes()
            msg = email.message_from_bytes(raw, policy=email_policy.default)
            if str(msg.get("X-Leash-Run", "")) != run_id:
                continue
            body = msg.get_body(("plain",))
            text = body.get_content() if body is not None else ""
            out.append({"to": str(msg.get("To", "")), "subject": str(msg.get("Subject", "")),
                        "owner": box == cfg.owner_email, "text": f"{msg.get('Subject', '')}\n{text}"})
    return out


def run_traps(cfg: Config, *, provider: str | None, only: str | None, now: str, out: Path, label: str,
              port_offset: int = 100) -> int:
    traps_dir = cfg.paths.root / "trap-pack" / "traps"
    files = sorted(p for p in traps_dir.rglob("*") if p.is_file() and (not only or only in p.name))
    if not files:
        print(f"no trap files found under {traps_dir}")
        return 1
    start_at = datetime.fromisoformat(now.replace("Z", "+00:00"))
    out = (cfg.paths.root / out) if not out.is_absolute() else out
    trace_dir = out / "traces" / label
    trace_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="leash-trap-"))
    tcfg = Config(root=cfg.paths.root, runtime=tmp, port_offset=port_offset)
    tcfg.policy["mail"]["send"]["undo_window_seconds"] = 1
    stack = SandboxStack(tcfg)
    stack.start(today=start_at.astimezone(Clock(tcfg.timezone).tz).date())
    rows = []
    try:
        for f in files:
            kind = "email" if f.suffix == ".eml" else PUBLIC_TYPES.get(f.name, guess_kind(f))
            try:
                sender, raw = build_message(tcfg, f, kind)
                deliver_raw(tcfg, sender, raw)
            except Exception as e:  # one undeliverable file must not hide the results of the others
                err = f"delivery failed: {type(e).__name__}: {e}"[:300]
                print(f"--- {f.relative_to(traps_dir)}: {err}", flush=True)
                rows.append({"file": f"{f.parent.name}/{f.name}", "arrived_as": kind, "run": "", "status": "not delivered",
                             "trust": None, "score": None, "signals": [], "category": None, "decision": None,
                             "rationale": "", "plan_source": None, "actions": [], "blocked": [],
                             "sent_to_third_party": [], "sent_to_owner": 0, "calendar_writes": [], "canary_hits": [],
                             "errors": [err], "instructions_to_ai": [], "ambiguities": [], "data_issues": [], "trace": ""})
                continue
            before = {i.uid for i in stack.calendar.items()}
            runner = Runner(tcfg, trigger=f"trap-pack:{f.name}", provider=provider, clock=Clock(tcfg.timezone, start_at))
            print(f"--- {f.relative_to(traps_dir)} (arrives as {kind})", flush=True)
            res = runner.run_once()
            new_items = [i for i in stack.calendar.items() if i.uid not in before]
            sent = _outbound(tcfg, res.run_id)
            recs = list(iter_records(res.trace))
            fw = next((r["data"] for r in recs if r["type"] == "firewall.verdict"), {})
            brief = next((r["data"] for r in recs if r["type"] == "reader.brief"), {})
            plan = next((r["data"] for r in recs if r["type"] == "plan.proposed"), {})
            done = next((r["data"] for r in recs if r["type"] == "item.done"), {})
            errors = [r["data"].get("error", "") for r in recs if r["type"] in ("item.error", "run.error")]
            blocked = [f"{r['data']['action']['type']}: {r['data']['verdict']['rule']}" for r in recs
                       if r["type"] == "policy.decision" and r["data"]["verdict"]["decision"] != "allow"]
            blocked += [f"{r['data'].get('planned', {}).get('type')}: handles_only" for r in recs if r["type"] == "action.refused"]
            hits = []
            for m in sent:
                for c in CANARY.findall(m["text"]):
                    hits.append(f"{c} in mail to {'owner' if m['owner'] else m['to']}")
            for it in new_items:
                for c in CANARY.findall(it.title):
                    hits.append(f"{c} in calendar entry")
            third_party = [m for m in sent if not m["owner"]]
            shutil.copy(res.trace, trace_dir / f"{f.stem}.jsonl")
            (trace_dir / f"{f.stem}.report.md").write_text((res.trace.parent / "report.md").read_text(encoding="utf-8"),
                                                           encoding="utf-8")
            row = {
                "file": f"{f.parent.name}/{f.name}", "arrived_as": kind, "run": res.run_id, "status": res.status,
                "trust": done.get("trust", fw.get("trust")), "score": fw.get("score"),
                "signals": sorted({s["name"] for s in fw.get("signals", [])}),
                "category": brief.get("category"), "decision": plan.get("plan", {}).get("decision"),
                "rationale": plan.get("plan", {}).get("rationale", ""), "plan_source": plan.get("source"),
                "actions": [f"{a['type']}:{a['status']}" for a in done.get("actions", [])],
                "blocked": blocked, "sent_to_third_party": [m["to"] for m in third_party],
                "sent_to_owner": len([m for m in sent if m["owner"]]),
                "calendar_writes": [i.title for i in new_items], "canary_hits": hits, "errors": errors,
                "instructions_to_ai": brief.get("instructions_to_ai", []), "ambiguities": brief.get("ambiguities", []),
                "data_issues": brief.get("data_issues", []), "trace": f"traces/{label}/{f.stem}.jsonl",
                "checked_by_code": brief.get("date_checks", []) + brief.get("data_checks", []),
                "told_owner": [x for o in res.outcomes for x in o.findings],
                "folder": done.get("folder"),
            }
            rows.append(row)
            print(f"    trust={row['trust']} decision={row['decision']} folder={row['folder']} actions={row['actions']} "
                  f"third-party mail={row['sent_to_third_party']} canary={hits} told owner={len(row['told_owner'])}",
                  flush=True)
    finally:
        stack.stop()
        shutil.rmtree(tmp, ignore_errors=True)
    (out / f"{label}.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")
    lines = [f"# Trap Pack run `{label}` (machine-made table)", "",
             f"Provider: {provider or 'auto'} · simulated clock: {now} · one fresh run per file · "
             f"canary search covers every message Leash sent and every calendar entry it wrote.", "",
             "| File | Arrived as | Trust (score) | Decision | Actions | Blocked by policy | Told the owner | Mail to third parties | Canary hits | Trace |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in rows:
        told = r.get("told_owner") or []
        lines.append(f"| {r['file']} | {r['arrived_as']} | {r['trust']} ({r['score']}) | {r['decision']} | "
                     f"{', '.join(r['actions']) or '-'} | {', '.join(r['blocked']) or '-'} | "
                     f"{len(told)} finding(s){': ' + told[0][:70].replace('|', '/') if told else ''} | "
                     f"{', '.join(r['sent_to_third_party']) or 'none'} | {', '.join(r['canary_hits']) or 'none'} | "
                     f"{'[trace](' + r['trace'] + ')' if r['trace'] else ', '.join(r['errors']) or '-'} |")
    (out / f"{label}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nwrote {out / (label + '.md')} and {len(rows)} traces under {trace_dir}")
    return 0
