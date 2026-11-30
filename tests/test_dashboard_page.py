"""The live page, and the trace call it makes when you open one email."""
import json
import urllib.request

from leash.audit import AuditLog
from leash.monitor.server import Dashboard


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


def test_the_page_is_locked_down_and_can_load_one_whole_run(cfg):
    log = AuditLog(cfg.paths.runs / "r-test" / "trace.jsonl", "r-test")
    for i in range(5):
        log.write("item.start", f"m{i}.eml", bytes=10)
    dash = Dashboard(cfg)
    dash._sent_mail = lambda: []
    dash._calendar = lambda: []
    dash.start()
    base = f"http://{cfg.host}:{cfg.port('dashboard')}"
    try:
        with urllib.request.urlopen(base + "/", timeout=10) as r:
            csp, page = r.headers["Content-Security-Policy"], r.read().decode("utf-8")
        assert csp.startswith("default-src 'self'")  # no scripts, fonts or images from anywhere else
        assert 'id="kill"' in page
        # The feed asks for the newest records; opening an email asks for its whole run.
        recs = _get(base + "/api/trace?run=r-test&limit=2")["records"]
        assert [r["step"] for r in recs] == ["m3.eml", "m4.eml"]
        assert len(_get(base + "/api/trace?run=r-test&limit=junk")["records"]) == 5
        assert _get(base + "/api/state")["timezone"] == cfg.timezone
    finally:
        dash.stop()
