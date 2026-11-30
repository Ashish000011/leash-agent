"""Model access. `make_llm` picks Groq, Gemini, the offline mock, the hijacked red-team model, or a replay."""
from __future__ import annotations

import os
from pathlib import Path

from ..audit import AuditLog
from ..clock import Clock
from ..config import Config
from ..killswitch import KillSwitch
from .base import LLMAuthError, LLMError, LLMResult, LLMUnavailable, Meter  # noqa: F401
from .mock import MockLLM
from .openai_compat import OpenAICompatLLM
from .replay import ReplayLLM


def resolve_provider(cfg: Config, provider: str | None = None) -> str:
    p = (provider or os.environ.get("LEASH_PROVIDER") or cfg.agt("llm.provider", "auto") or "auto").lower()
    if p == "auto":
        if os.environ.get(cfg.agt("llm.groq.key_env", "GROQ_API_KEY")):
            return "groq"
        if os.environ.get(cfg.agt("llm.gemini.key_env", "GEMINI_API_KEY")):
            return "gemini"
        return "mock"
    return "local" if p == "ollama" else p  # "ollama" is another name for the local provider


def local_settings(cfg: Config) -> dict:
    """The [llm.local] section with LEASH_LOCAL_BASE_URL and LEASH_LOCAL_MODEL applied on top."""
    sec = dict(cfg.agt("llm.local", {}) or {})
    sec["base_url"] = os.environ.get("LEASH_LOCAL_BASE_URL") or sec.get("base_url") or "http://localhost:11434/v1"
    sec["models"] = [os.environ.get("LEASH_LOCAL_MODEL") or (sec.get("models") or ["qwen2.5:7b"])[0]]
    return sec


def make_llm(cfg: Config, ks: KillSwitch, audit: AuditLog, meter: Meter, clock: Clock,
             provider: str | None = None, replay_trace: Path | None = None):
    if replay_trace is not None:
        return ReplayLLM(replay_trace, audit, meter)
    p = resolve_provider(cfg, provider)
    if p == "mock":
        return MockLLM(audit, meter, clock, cfg)
    if p == "hostile":  # red team only: a model that obeys every injection (see llm/hostile.py)
        from .hostile import HostileLLM
        return HostileLLM(audit, meter, clock, cfg)
    sec = local_settings(cfg) if p == "local" else cfg.agt(f"llm.{p}")
    if not sec:
        raise SystemExit(f"Unknown LLM provider {p!r}. Use groq, gemini, local (or ollama) or mock.")
    if p == "local":  # no key needed; a local server ignores it, so a placeholder is sent
        key = os.environ.get("LEASH_LOCAL_API_KEY") or "not-needed"
    else:
        key = os.environ.get(sec["key_env"], "")
    if not key:
        raise SystemExit(f"{sec['key_env']} is not set. Put it in .env (see .env.example) or use LEASH_PROVIDER=mock.")
    return OpenAICompatLLM(
        provider=p, base_url=sec["base_url"], api_key=key, models=list(sec["models"]),
        strict_models=set(sec.get("strict_schema_models", [])), tpm=int(sec.get("tokens_per_minute", 8000)),
        timeout=float(cfg.agt("llm.timeout_seconds", 60)), max_retries=int(cfg.agt("llm.max_retries", 3)),
        reasoning_effort=sec.get("reasoning_effort"), price_in=float(sec.get("price_in_per_m", 0)),
        price_out=float(sec.get("price_out_per_m", 0)), ks=ks, audit=audit, meter=meter,
        prompt_guard_model=sec.get("prompt_guard_model"),
        response_format=sec.get("response_format", "json_schema"),
    )
