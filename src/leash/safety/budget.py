"""Hard stop conditions for one run ("knows when to stop")."""
from __future__ import annotations

from ..config import Config


class BudgetExceeded(Exception):
    pass


class Budget:
    def __init__(self, cfg: Config):
        b = cfg.pol("budget", {})
        self.max_items = int(b.get("max_items_per_run", 25))
        self.max_calls = int(b.get("max_llm_calls", 80))
        self.max_tokens = int(b.get("max_tokens", 150000))
        self.max_seconds = float(b.get("max_wall_seconds", 900))
        self.max_errors = int(b.get("max_consecutive_errors", 3))

    def limits(self) -> dict:
        return {"max_items": self.max_items, "max_llm_calls": self.max_calls, "max_tokens": self.max_tokens,
                "max_wall_seconds": self.max_seconds, "max_consecutive_errors": self.max_errors}

    def check(self, *, items_done: int, llm_calls: int, tokens: int, elapsed: float, consecutive_errors: int) -> None:
        if items_done >= self.max_items:
            raise BudgetExceeded(f"item limit reached ({self.max_items} per run); the rest wait for the next run")
        if llm_calls >= self.max_calls:
            raise BudgetExceeded(f"model-call budget used up ({self.max_calls} calls)")
        if tokens >= self.max_tokens:
            raise BudgetExceeded(f"token budget used up ({tokens} >= {self.max_tokens})")
        if elapsed >= self.max_seconds:
            raise BudgetExceeded(f"time budget used up ({elapsed:.0f}s >= {self.max_seconds:.0f}s)")
        if consecutive_errors >= self.max_errors:
            raise BudgetExceeded(f"circuit breaker: {consecutive_errors} errors in a row")
