"""The static replay page under docs/replay/: the files exist and parse, and publish nothing private."""
import json
import re
from pathlib import Path

REPLAY = Path(__file__).resolve().parent.parent / "docs" / "replay"
RUNS = ["r20261130-170549-290e", "r20261130-170807-2be9", "r20261130-170916-11aa"]
PUBLISHED = [p for p in REPLAY.rglob("*") if p.is_file()]

ADDRESS = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
SANDBOX = re.compile(r"(^|\.)(test|example\.org|example\.com|example\.net|examp1e\.com)$", re.I)
PATH = re.compile(r"[A-Za-z]:[\\/](?:Users|Windows|Program|agentware|home)|/(?:Users|home)/\w|\\\\Users\\\\", re.I)


def text(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def test_files_exist_and_parse():
    assert (REPLAY / "index.html").is_file() and (REPLAY / "build.py").is_file()
    tl = json.loads(text(REPLAY / "data" / "timeline.json"))
    assert tl["frames"] and tl["dur"] > 60 and "s" in tl["frames"][0]
    for run in RUNS:
        t = json.loads(text(REPLAY / "data" / f"trace-{run}.json"))
        assert t["run"] == run and t["records"] and t["records"][0]["seq"] == 1
    assert sum(p.stat().st_size for p in PUBLISHED) < 3_000_000


def test_page_has_shim_note_and_controls():
    page = text(REPLAY / "index.html")
    assert "Replay of a real run recorded on 30 Nov 2026. Nothing here is live." in page
    for needle in ("window.EventSource=class", "window.fetch=async", 'id="rp-seek"', 'data-s="16"', "const esc="):
        assert needle in page
    assert "https://" not in page.replace("http://www.w3.org", "") and "http://" not in page.replace("http://www.w3.org", "")


def test_nothing_private_is_published():
    for p in PUBLISHED:
        body = text(p)
        assert not PATH.search(body), f"absolute path in {p.name}"
        assert not re.search(r'"token"\s*:\s*"', body), f"token in {p.name}"
        assert not re.search(r"\b(gsk_|sk-[A-Za-z0-9]{16}|ghp_|xox[bp]-)", body), f"key in {p.name}"
        for m in ADDRESS.finditer(body):
            assert SANDBOX.search(m.group(1)), f"outside address {m.group(0)} in {p.name}"
