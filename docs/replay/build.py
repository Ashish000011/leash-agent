"""Build the replay page. Standard library only.

    python docs/replay/build.py path/to/states.jsonl

It writes, next to this file:
    index.html              the real dashboard page plus a small replay shim and control bar
    data/timeline.json      the recorded /api/state and /api/verify answers, one entry per change
    data/trace-<run>.json   each run's audit trail, in the shape /api/trace returns

states.jsonl is the recording of the dashboard's own API during the demo on 30 Nov 2026, one line per
second: {"t", "state", "verify"}, with the token already removed. The audit trails come from traces/.
The page is made from src/leash/monitor/static/index.html plus replay.css, replay.html and replay.js.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PAGE = ROOT / "src" / "leash" / "monitor" / "static" / "index.html"
RUNS = ["r20261130-170549-290e", "r20261130-170807-2be9", "r20261130-170916-11aa"]
# One address in the recorded phishing mail was on example.net. The published files keep to the sandbox
# domains, so it is written as example.org here. Nothing the page does depends on it.
SWAPS = {"example.net": "example.org"}


def clean(text: str) -> str:
    for a, b in SWAPS.items():
        text = text.replace(a, b)
    return text


def dump(obj) -> str:
    return clean(json.dumps(obj, separators=(",", ":"), ensure_ascii=False))


def pick(d: dict, keys) -> dict:
    return {k: d.get(k) for k in keys}


def slim_state(s: dict) -> dict:
    """Only the fields the page reads. No token, no wall-clock 'now', no process ids."""
    sup = s.get("supervisor")
    return {
        **pick(s, ("owner", "timezone", "kill", "latest_run", "risk_budget", "undo_window_s")),
        "supervisor": {"running": bool(sup.get("running")), "run_id": sup.get("run_id")} if sup else None,
        "pending": [{**pick(p, ("id", "type", "status", "reason", "to", "subject", "run")),
                     "seconds_left": None if p.get("seconds_left") is None else round(p["seconds_left"], 1)}
                    for p in s.get("pending", [])],
        "runs": [pick(r, ("id", "started_at", "status", "stop_reason", "items", "llm_calls", "tokens", "risk_spent"))
                 for r in s.get("runs", [])],
        "messages": [pick(m, ("key", "run_id", "subject", "sender", "trust", "decision", "folder", "summary", "updated_at"))
                     for m in s.get("messages", [])],
        "sent": [pick(m, ("to", "subject", "owner", "mtime", "run", "body")) for m in s.get("sent", [])],
        "calendar": [pick(c, ("kind", "title", "start", "status")) for c in s.get("calendar", [])],
    }


def build_timeline(states: Path) -> dict:
    rows = [json.loads(line) for line in states.read_text(encoding="utf-8").splitlines() if line.strip()]
    t0 = rows[0]["t"]
    frames, last_s, last_v = [], None, None
    for r in rows:
        s, v = slim_state(r["state"]), r.get("verify")
        f = {"t": round(r["t"] - t0, 1)}
        if s != last_s:  # unchanged consecutive states are dropped
            f["s"], last_s = s, s
        if v != last_v:
            f["v"], last_v = v, v
        if len(f) > 1:
            frames.append(f)
    return {"t0": t0, "dur": round(rows[-1]["t"] - t0, 1), "frames": frames}


def build_page() -> str:
    page = PAGE.read_text(encoding="utf-8")
    css = (HERE / "replay.css").read_text(encoding="utf-8")
    bar = (HERE / "replay.html").read_text(encoding="utf-8")
    shim = (HERE / "replay.js").read_text(encoding="utf-8")
    marker = "\n<script>\nconst $="
    assert marker in page, "the dashboard's script block moved; update build.py"
    page = page.replace("</style>", css + "</style>", 1)
    page = page.replace("<body>", "<body>\n" + bar, 1)
    page = page.replace(marker, "\n<script>\n" + shim + "</script>" + marker, 1)
    return page.replace("<title>Leash</title>", "<title>Leash replay</title>", 1)


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    data = HERE / "data"
    data.mkdir(exist_ok=True)
    for old in data.glob("*.json"):
        old.unlink()
    (data / "timeline.json").write_text(dump(build_timeline(Path(sys.argv[1]))), encoding="utf-8")
    for run in RUNS:
        lines = (ROOT / "traces" / run / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        recs = [json.loads(line) for line in lines if line.strip()]
        (data / f"trace-{run}.json").write_text(dump({"run": run, "records": recs}), encoding="utf-8")
    (HERE / "index.html").write_text(clean(build_page()), encoding="utf-8", newline="\n")
    total = sum(p.stat().st_size for p in HERE.rglob("*") if p.suffix in (".json", ".html"))
    print(f"wrote index.html and {len(RUNS) + 1} data files, {total / 1e6:.2f} MB")


if __name__ == "__main__":
    main()
