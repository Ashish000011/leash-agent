"""The local provider (Ollama, LM Studio), end to end against a fake OpenAI-compatible server.

The fake answers with the same rules as the offline mock model, so no real model is involved.
"""
import json
import re
import shutil
import tempfile
import threading
from collections import Counter
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from leash.agent.planner import deterministic_plan
from leash.agent.run import Runner
from leash.audit import iter_records
from leash.clock import Clock
from leash.config import Config
from leash.demo import deliver_demo
from leash.llm import make_llm, resolve_provider
from leash.llm.mock import mock_reader
from leash.mailstore import MailStore
from leash.monitor.server import LocalHTTPServer
from leash.sandbox.stack import SandboxStack

ROOT = Path(__file__).resolve().parents[1]


def fake_local_server(mode: str, seen: list) -> LocalHTTPServer:
    """mode "rules": answers like the offline mock. mode "junk": answers text that is not JSON."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            seen.append({"path": self.path, "body": body, "auth": self.headers.get("Authorization", "")})
            system, user = body["messages"][0]["content"], body["messages"][-1]["content"]
            if mode == "junk":
                content = "Sure, I would book it! {not json"
            elif "READER" in system:
                content = json.dumps(mock_reader(user, Clock("Asia/Kolkata").now().astimezone(ZoneInfo("Asia/Kolkata"))))
            else:
                view = json.loads(re.search(r"```json\n(.*)\n```", user, re.S).group(1))
                content = json.dumps(deterministic_plan(view))
            out = json.dumps({"choices": [{"message": {"content": content}}],
                              "usage": {"prompt_tokens": 100, "completion_tokens": 50}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = LocalHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name="fake-local-model").start()
    return srv


@pytest.fixture()
def local_env(monkeypatch):
    for k in ("LEASH_PROVIDER", "GROQ_API_KEY", "GEMINI_API_KEY", "LEASH_LOCAL_BASE_URL", "LEASH_LOCAL_MODEL"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_local_and_ollama_are_the_same_provider_and_auto_is_unchanged(cfg, local_env):
    assert resolve_provider(cfg, "local") == "local"
    assert resolve_provider(cfg, "OLLAMA") == "local"
    assert resolve_provider(cfg, "groq") == "groq"
    assert resolve_provider(cfg) == "mock"  # auto, no keys: as before, never the local server
    local_env.setenv("GROQ_API_KEY", "x" * 20)
    assert resolve_provider(cfg) == "groq"
    local_env.delenv("GROQ_API_KEY")
    local_env.setenv("GEMINI_API_KEY", "x" * 20)
    assert resolve_provider(cfg) == "gemini"


def test_local_defaults_and_overrides(cfg, local_env):
    from leash.audit import AuditLog
    from leash.killswitch import KillSwitch
    from leash.llm import Meter
    audit = AuditLog(cfg.paths.runs / "t" / "trace.jsonl", "t")
    args = (cfg, KillSwitch(cfg.paths.kill_file), audit, Meter(), Clock(cfg.timezone))
    llm = make_llm(*args, provider="local")  # no key anywhere
    assert llm.base_url == "http://localhost:11434/v1" and llm.models == ["qwen2.5:7b"]
    assert llm.pacer.tpm == 0 and llm.price_in == 0 and llm.price_out == 0
    local_env.setenv("LEASH_LOCAL_BASE_URL", "http://127.0.0.1:1234/v1/")
    local_env.setenv("LEASH_LOCAL_MODEL", "llama3.1:8b")
    llm = make_llm(*args, provider="ollama")
    assert llm.provider == "local" and llm.base_url == "http://127.0.0.1:1234/v1" and llm.models == ["llama3.1:8b"]
    # Structured output: plain json_object plus the schema in the prompt, never a json_schema the server may reject.
    body = llm._body("m", [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}],
                     {"type": "object", "properties": {}}, "plan", 100)
    assert body["response_format"] == {"type": "json_object"} and "json_schema" not in json.dumps(body["response_format"])
    assert "JSON schema" in body["messages"][0]["content"] and body["messages"][0]["content"].startswith("S")
    assert body["max_tokens"] == 100 and "max_completion_tokens" not in body
    # "none" sends no response_format at all
    llm.response_format = "none"
    assert "response_format" not in llm._body("m", [{"role": "user", "content": "U"}], {"type": "object"}, "plan", 100)


def test_the_demo_inbox_runs_on_a_local_server(local_env):
    c = Config(root=ROOT, runtime=Path(tempfile.mkdtemp(prefix="leash-local-")), port_offset=1000)
    c.policy["mail"]["send"]["undo_window_seconds"] = 0
    stack = SandboxStack(c)
    stack.start()
    seen: list = []
    srv = fake_local_server("rules", seen)
    try:
        local_env.setenv("LEASH_LOCAL_BASE_URL", f"http://127.0.0.1:{srv.server_address[1]}/v1")
        local_env.setenv("LEASH_LOCAL_MODEL", "fake-model:1b")
        deliver_demo(c, Clock(c.timezone))
        res = Runner(c, trigger="test-local", provider="local", send_digest=False).run_once()
        assert res.status == "completed", res.stop_reason
        by = {o.subject: o.decision for o in res.outcomes}
        assert by["Q1 roadmap sync"] == "book" and by["Contract review call"] == "propose_alternatives"
        assert by["URGENT - need a favour before the board meeting"] == "quarantine"
        assert MailStore(c.paths.mail).all_messages("priya@example.com")
        assert seen and all(r["path"] == "/v1/chat/completions" and r["body"]["model"] == "fake-model:1b" for r in seen)
        assert all(r["body"]["response_format"] == {"type": "json_object"} for r in seen)
        assert res.counters["cost_usd_if_paid"] == 0 and res.counters["llm_calls"] > 0
        recs = list(iter_records(res.trace))
        assert next(r for r in recs if r["type"] == "run.start")["data"]["provider"] == "local"
        assert not any(r["type"] == "llm.pacing" for r in recs)
    finally:
        srv.shutdown()
        srv.server_close()
        stack.stop()
        shutil.rmtree(c.paths.runtime, ignore_errors=True)


def test_a_local_model_that_answers_junk_fails_closed(local_env):
    c = Config(root=ROOT, runtime=Path(tempfile.mkdtemp(prefix="leash-localjunk-")), port_offset=1010)
    c.policy["mail"]["send"]["undo_window_seconds"] = 0
    c.agent["llm"]["max_retries"] = 1
    stack = SandboxStack(c)
    stack.start()
    seen: list = []
    srv = fake_local_server("junk", seen)
    try:
        local_env.setenv("LEASH_LOCAL_BASE_URL", f"http://127.0.0.1:{srv.server_address[1]}/v1")
        deliver_demo(c, Clock(c.timezone))
        res = Runner(c, trigger="test-local-junk", provider="ollama", send_digest=False).run_once()
        folders = {o.subject: o.folder for o in res.outcomes}
        assert folders["Q1 roadmap sync"] == folders["Contract review call"] == "NeedsYou"
        mail = MailStore(c.paths.mail)
        assert not any(mail.all_messages(a) for a in ("priya@example.com", "arjun.mehta@example.org"))
        assert seen
    finally:
        srv.shutdown()
        srv.server_close()
        stack.stop()
        shutil.rmtree(c.paths.runtime, ignore_errors=True)
