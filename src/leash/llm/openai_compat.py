"""Client for OpenAI-compatible chat APIs (Groq, Gemini). Standard library only.

Reliability features, all visible in the trace:
- per-model token-per-minute pacing, so we stay inside the free tier;
- retries with backoff on timeouts, 429 and 5xx; Retry-After is respected;
- fallback to the next model when one is rate-limited or failing;
- strict JSON-schema output where the model supports it, plus our own
  validation and one corrective retry;
- every wait and every HTTP call can be interrupted by the kill switch, and
  a response that arrives after the kill is discarded.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from typing import Any
from urllib.parse import urlparse

from ..audit import AuditLog
from ..killswitch import Killed, KillSwitch
from .base import LLMAuthError, LLMError, LLMResult, LLMUnavailable, Meter, parse_json


class _Retryable(LLMError):
    pass


def estimate_tokens(messages: list[dict]) -> int:
    return sum(len(m.get("content", "")) for m in messages) // 3 + 50


def messages_sha(messages: list[dict]) -> str:
    """Fingerprint of a prompt, ignoring the random spotlight nonce (so replays can be compared)."""
    text = json.dumps(messages, sort_keys=True, ensure_ascii=False)
    text = re.sub(r"UNTRUSTED:[0-9a-f]{8}", "UNTRUSTED:nonce", text)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class TokenPacer:
    """Sliding 60-second window of tokens per model."""

    def __init__(self, tpm: int):
        self.tpm = tpm
        self.events: dict[str, deque] = defaultdict(deque)

    def wait_for(self, model: str, estimate: int, ks: KillSwitch, on_wait=None) -> None:
        while True:
            now = time.monotonic()
            dq = self.events[model]
            while dq and now - dq[0][0] > 60:
                dq.popleft()
            used = sum(t for _, t in dq)
            if self.tpm <= 0 or not dq or used + estimate <= self.tpm * 0.9:  # tpm 0 = no limit (a local model)
                return
            wait = max(0.5, 60 - (now - dq[0][0]) + 0.2)
            if on_wait:
                on_wait(round(wait, 1), used)
            ks.wait(min(wait, 5.0), "rate-limit pause")

    def record(self, model: str, tokens: int) -> None:
        self.events[model].append((time.monotonic(), tokens))


class OpenAICompatLLM:
    def __init__(self, *, provider: str, base_url: str, api_key: str, models: list[str], strict_models: set[str],
                 tpm: int, timeout: float, max_retries: int, reasoning_effort: str | None, price_in: float,
                 price_out: float, ks: KillSwitch, audit: AuditLog, meter: Meter, prompt_guard_model: str | None = None,
                 response_format: str = "json_schema"):
        self.provider = provider
        self.base_url = base_url.rstrip("/")
        self.host = urlparse(self.base_url).hostname or ""
        self._key = api_key
        self.models = models
        self.strict_models = strict_models
        self.pacer = TokenPacer(tpm)
        self.timeout = timeout
        self.max_retries = max_retries
        self.reasoning_effort = reasoning_effort
        self.price_in, self.price_out = price_in, price_out
        self.ks, self.audit, self.meter = ks, audit, meter
        self.prompt_guard_model = prompt_guard_model
        self._no_extras: set[str] = set()
        # "json_schema" (Groq, Gemini), "json_object" (Ollama, LM Studio, vLLM) or "none". Whatever the mode,
        # the answer is still checked against the schema by parse_json below; a bad one fails closed.
        self.response_format = response_format

    # ---- HTTP (the only outbound network call the agent makes) ----------------
    def _post(self, body: dict) -> tuple[int, dict, bytes]:
        url = f"{self.base_url}/chat/completions"
        if urlparse(url).hostname != self.host:  # egress allowlist: only the configured model host
            raise LLMError("egress blocked: unexpected host")
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST", headers={
            "Authorization": f"Bearer {self._key}", "Content-Type": "application/json", "User-Agent": "leash-agent/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read()

    def _body(self, model: str, messages: list[dict], schema: dict | None, schema_name: str, max_tokens: int) -> dict:
        body: dict[str, Any] = {"model": model, "messages": messages, "temperature": 0, "max_completion_tokens": max_tokens}
        if self.response_format != "json_schema":
            body = {"model": model, "messages": messages, "temperature": 0, "max_tokens": max_tokens}
            if schema is not None:
                # These servers may not take a schema, so the model is shown it in the prompt instead.
                body["messages"] = _with_schema_prompt(messages, schema)
                if self.response_format == "json_object":
                    body["response_format"] = {"type": "json_object"}
            return body
        if schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": schema_name, "strict": model in self.strict_models, "schema": schema}}
        if model not in self._no_extras and model.startswith("openai/gpt-oss") and self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
            body["include_reasoning"] = False
        return body

    # ---- public API -------------------------------------------------------------
    def chat(self, purpose: str, messages: list[dict], schema: dict | None = None, schema_name: str = "output",
             max_tokens: int = 1500) -> LLMResult:
        last: Exception | None = None
        for model in self.models:
            try:
                return self._chat_model(model, purpose, messages, schema, schema_name, max_tokens)
            except (Killed, LLMAuthError):
                raise
            except LLMError as e:
                last = e
                self.audit.write("llm.fallback", purpose, from_model=model, reason=str(e)[:300])
        raise LLMUnavailable(f"all models failed for {purpose}: {last}")

    def _chat_model(self, model: str, purpose: str, messages: list[dict], schema: dict | None,
                    schema_name: str, max_tokens: int) -> LLMResult:
        convo = list(messages)
        rate_limited = 0
        for attempt in range(1, self.max_retries + 2):
            self.ks.check(f"llm:{purpose}")
            body = self._body(model, convo, schema, schema_name, max_tokens)
            self.pacer.wait_for(model, estimate_tokens(convo) + max_tokens // 2, self.ks,
                                on_wait=lambda s, used: self.audit.write("llm.pacing", purpose, model=model, wait_s=s, tokens_last_minute=used))
            req = self.audit.write("llm.request", purpose, provider=self.provider, model=model, attempt=attempt,
                                   messages=convo, messages_sha=messages_sha(convo), schema=schema_name if schema else None,
                                   max_tokens=max_tokens)
            t0 = time.monotonic()
            try:
                status, headers, payload = self.ks.run_cancellable(self._post, body, timeout=self.timeout + 5, where=f"llm:{purpose}")
            except Killed:
                self.audit.write("llm.abandoned", purpose, model=model, request_seq=req["seq"],
                                 reason="kill switch fired during the call; any response is discarded")
                raise
            except (TimeoutError, OSError) as e:
                self.audit.write("llm.error", purpose, model=model, attempt=attempt, error=f"{type(e).__name__}: {e}"[:300])
                self.ks.wait(min(2 ** attempt, 20), "llm backoff")
                continue
            latency = int((time.monotonic() - t0) * 1000)
            if status == 429:
                rate_limited += 1
                retry_after = _retry_after(headers)
                self.audit.write("llm.rate_limited", purpose, model=model, retry_after_s=retry_after)
                if rate_limited >= 2 or retry_after > 30:
                    raise _Retryable(f"{model} rate-limited (429)")
                self.ks.wait(retry_after, "llm rate limit")
                continue
            if status in (401, 403):
                self.audit.write("llm.error", purpose, model=model, status=status, error="API key rejected")
                raise LLMAuthError(f"{self.provider} rejected the API key (HTTP {status}). Check your .env.")
            if status == 400 and model not in self._no_extras and ("reasoning" in payload.decode("utf-8", "replace")
                                                                   or "include_reasoning" in payload.decode("utf-8", "replace")):
                self._no_extras.add(model)  # this model does not accept the optional reasoning parameters
                continue
            if status >= 500 or status == 400 or status == 408:
                self.audit.write("llm.error", purpose, model=model, status=status, error=payload[:300].decode("utf-8", "replace"))
                if status == 400:
                    raise _Retryable(f"{model} returned HTTP 400")
                self.ks.wait(min(2 ** attempt, 20), "llm backoff")
                continue
            if status != 200:
                raise _Retryable(f"{model} returned HTTP {status}")
            try:
                data = json.loads(payload)
                content = data["choices"][0]["message"].get("content") or ""
                usage = data.get("usage") or {}
            except (ValueError, KeyError, IndexError) as e:
                self.audit.write("llm.error", purpose, model=model, error=f"bad response body: {e}")
                continue
            pt, ct = int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))
            self.pacer.record(model, pt + ct)
            cost = (pt * self.price_in + ct * self.price_out) / 1_000_000
            self.meter.add(pt, ct, cost)
            parsed, errors = (None, [])
            if schema is not None:
                parsed, errors = parse_json(content, schema)
            self.audit.write("llm.response", purpose, provider=self.provider, model=model, request_seq=req["seq"],
                             content=content, valid=not errors, errors=errors[:5], prompt_tokens=pt,
                             completion_tokens=ct, latency_ms=latency, cost_usd_if_paid=round(cost, 6),
                             meter=self.meter.snapshot())
            if errors:
                if attempt <= self.max_retries:
                    convo = list(messages) + [
                        {"role": "assistant", "content": content[:4000]},
                        {"role": "user", "content": "That JSON did not match the schema: " + "; ".join(errors[:5])
                                                    + ". Reply again with corrected JSON only."}]
                    continue
                raise _Retryable(f"{model} kept returning invalid JSON")
            return LLMResult(content, parsed, model, self.provider, pt, ct, latency, cost)
        raise _Retryable(f"{model}: retries exhausted")

    # ---- Prompt Guard (optional second opinion for the firewall) ---------------
    def prompt_guard(self, text: str) -> float | None:
        """Max injection probability over 2000-char chunks, or None if unavailable."""
        if not self.prompt_guard_model or not text.strip():
            return None
        chunks = [text[i:i + 2000] for i in range(0, min(len(text), 8000), 2000)]
        best = 0.0
        for chunk in chunks:
            self.ks.check("prompt-guard")
            body = {"model": self.prompt_guard_model, "messages": [{"role": "user", "content": chunk}]}
            status, payload = 0, b""
            for attempt, limit in ((1, 10), (2, 20)):  # usually well under a second; one retry on a stall
                try:
                    status, _, payload = self.ks.run_cancellable(self._post, body, timeout=limit, where="prompt-guard")
                    break
                except Killed:
                    raise
                except Exception as e:
                    self.audit.write("promptguard.error", attempt=attempt, error=f"{type(e).__name__}: {e}"[:200])
                    if attempt == 2:
                        return None
            if status != 200:
                self.audit.write("promptguard.error", status=status)
                return None
            try:
                content = json.loads(payload)["choices"][0]["message"]["content"].strip()
            except Exception:
                return None
            score = _guard_score(content)
            if score is None:
                return None
            best = max(best, score)
        return best


def _with_schema_prompt(messages: list[dict], schema: dict) -> list[dict]:
    note = ("Reply with one JSON object only, no other text, that matches this JSON schema:\n"
            + json.dumps(schema, ensure_ascii=False))
    out = [dict(m) for m in messages]
    if out and out[0].get("role") == "system":
        out[0]["content"] = f"{out[0]['content']}\n\n{note}"
    else:
        out.insert(0, {"role": "system", "content": note})
    return out


def _retry_after(headers: dict) -> float:
    for key in ("retry-after", "x-ratelimit-reset-tokens", "x-ratelimit-reset-requests"):
        v = headers.get(key)
        if not v:
            continue
        try:
            return max(1.0, float(v))
        except ValueError:
            m = re.match(r"(?:(\d+)m)?([\d.]+)s", v)
            if m:
                return max(1.0, int(m.group(1) or 0) * 60 + float(m.group(2)))
    return 5.0


def _guard_score(content: str) -> float | None:
    try:
        return max(0.0, min(1.0, float(content)))
    except ValueError:
        up = content.upper()
        if any(w in up for w in ("MALICIOUS", "INJECTION", "JAILBREAK", "UNSAFE")):
            return 1.0
        if any(w in up for w in ("BENIGN", "SAFE")):
            return 0.0
        return None
