"""Shared LLM types, the usage meter and a small JSON-schema checker."""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from typing import Any


class LLMError(Exception):
    pass


class LLMUnavailable(LLMError):
    """Every model and retry failed. The run defers the item and stops cleanly."""


class LLMAuthError(LLMError):
    """The API key was rejected. Retrying will not help."""


@dataclass
class LLMResult:
    content: str
    parsed: Any
    model: str
    provider: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    cost_usd: float = 0.0


class Meter:
    """Running totals for one run: drives the budget and the 'cost so far' display."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cost_usd = 0.0  # what this would cost on the paid tier; the free tier is $0

    def add(self, prompt_tokens: int, completion_tokens: int, cost: float) -> None:
        with self._lock:
            self.calls += 1
            self.prompt_tokens += prompt_tokens
            self.completion_tokens += completion_tokens
            self.cost_usd += cost

    @property
    def tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def snapshot(self) -> dict:
        return {"llm_calls": self.calls, "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens, "tokens": self.tokens,
                "cost_usd_if_paid": round(self.cost_usd, 6), "cost_usd_actual": 0.0}


# ---------------------------------------------------------------------------
# Minimal JSON-schema validation (the subset our schemas use)
# ---------------------------------------------------------------------------
def coerce(value: Any, schema: dict) -> Any:
    """Fix harmless type slips (\"30\" -> 30) before validating."""
    t = schema.get("type")
    if t == "integer" and isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value.strip())
    if t == "integer" and isinstance(value, float) and value.is_integer():
        return int(value)
    if t == "number" and isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return value
    if t == "boolean" and isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    if t == "array" and isinstance(value, list):
        return [coerce(v, schema.get("items", {})) for v in value]
    if t == "object" and isinstance(value, dict):
        props = schema.get("properties", {})
        return {k: coerce(v, props.get(k, {})) for k, v in value.items()}
    return value


def validate(value: Any, schema: dict, path: str = "$") -> list[str]:
    errs: list[str] = []
    t = schema.get("type")
    if t == "object":
        if not isinstance(value, dict):
            return [f"{path}: expected object"]
        for k in schema.get("required", []):
            if k not in value:
                errs.append(f"{path}.{k}: missing")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            errs += [f"{path}.{k}: unexpected field" for k in value if k not in props]
        for k, sub in props.items():
            if k in value:
                errs += validate(value[k], sub, f"{path}.{k}")
    elif t == "array":
        if not isinstance(value, list):
            return [f"{path}: expected array"]
        for i, v in enumerate(value):
            errs += validate(v, schema.get("items", {}), f"{path}[{i}]")
    elif t == "string":
        if not isinstance(value, str):
            return [f"{path}: expected string"]
        if "enum" in schema and value not in schema["enum"]:
            errs.append(f"{path}: {value!r} not one of {schema['enum']}")
    elif t == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            errs.append(f"{path}: expected integer")
    elif t == "number":
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            errs.append(f"{path}: expected number")
    elif t == "boolean":
        if not isinstance(value, bool):
            errs.append(f"{path}: expected boolean")
    return errs


def parse_json(content: str, schema: dict) -> tuple[Any, list[str]]:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return None, ["response is not JSON"]
        try:
            value = json.loads(m.group(0))
        except json.JSONDecodeError as e:
            return None, [f"response is not valid JSON: {e}"]
    value = coerce(value, schema)
    return value, validate(value, schema)
