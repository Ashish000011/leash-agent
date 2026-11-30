"""Paths, secrets (.env) and the committed TOML configuration.

Secrets only ever come from environment variables or the git-ignored .env file.
Behaviour (permissions, limits, the sandbox world, models) lives in
config/*.toml, so a reviewer can read the whole policy in one place.
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def find_root() -> Path:
    """The repo root: $LEASH_HOME, else the nearest folder with config/policy.toml."""
    env = os.environ.get("LEASH_HOME")
    if env:
        return Path(env).resolve()
    here = Path.cwd().resolve()
    for candidate in (here, *here.parents):
        if (candidate / "config" / "policy.toml").exists():
            return candidate
    return Path(__file__).resolve().parents[2]


def load_dotenv(path: Path) -> None:
    """Minimal .env reader (KEY=VALUE lines). Real environment variables win."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class Paths:
    root: Path
    config: Path
    runtime: Path

    @property
    def mail(self) -> Path:
        return self.runtime / "mail"

    @property
    def calendar(self) -> Path:
        return self.runtime / "calendar"

    @property
    def runs(self) -> Path:
        return self.runtime / "runs"

    @property
    def db(self) -> Path:
        return self.runtime / "state.db"

    @property
    def kill_file(self) -> Path:
        return self.runtime / "KILL"

    @property
    def web(self) -> Path:
        return self.runtime / "web"


class Config:
    """Read-only view over config/{policy,world,agent}.toml plus runtime paths."""

    def __init__(self, root: Path | None = None, runtime: Path | None = None, port_offset: int = 0,
                 real: bool | None = None):
        root = (root or find_root()).resolve()
        load_dotenv(root / ".env")
        rt = runtime or Path(os.environ.get("LEASH_RUNTIME", str(root / "runtime")))
        self.paths = Paths(root=root, config=root / "config", runtime=Path(rt).resolve())
        self.port_offset = port_offset
        self.policy = self._load("policy.toml")
        self.world = self._load("world.toml")
        self.agent = self._load("agent.toml")
        # Real-inbox mode (`leash up --real`, docs/real-inbox.md). Off unless asked for: `leash up --real`
        # sets LEASH_INBOX=real for itself and the runs it starts. Settings in config/inbox.toml, secrets in .env.
        self.inbox = self._load("inbox.toml") if (self.paths.config / "inbox.toml").exists() else {}
        self.real = os.environ.get("LEASH_INBOX", "").strip().lower() == "real" if real is None else bool(real)
        if self.real:
            # Real addresses are outside the sandbox domains, so replies may go to the domains listed in
            # config/inbox.toml plus the owner's own (for the digest). Every other policy rule is unchanged,
            # and the run's trace records this list (run.start -> policy.send_domains).
            self.policy.setdefault("mail", {}).setdefault("send", {})["allowed_domains"] = self.real_send_domains

    def _load(self, name: str) -> dict[str, Any]:
        with open(self.paths.config / name, "rb") as f:
            return tomllib.load(f)

    @staticmethod
    def dig(d: dict, dotted: str, default: Any = None) -> Any:
        cur: Any = d
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def pol(self, dotted: str, default: Any = None) -> Any:
        return self.dig(self.policy, dotted, default)

    def wld(self, dotted: str, default: Any = None) -> Any:
        return self.dig(self.world, dotted, default)

    def agt(self, dotted: str, default: Any = None) -> Any:
        return self.dig(self.agent, dotted, default)

    def inb(self, dotted: str, default: Any = None) -> Any:
        return self.dig(self.inbox, dotted, default)

    # ---- convenience -------------------------------------------------------
    @property
    def owner_email(self) -> str:
        if self.real:  # the mailbox Leash reads, unless config/inbox.toml names another address
            return str(self.inb("real.owner_email", "") or os.environ.get("LEASH_IMAP_USER", "")).strip().lower()
        return str(self.wld("owner.email")).lower()

    @property
    def owner_name(self) -> str:
        if self.real:
            name = str(self.inb("real.owner_name", "") or "").strip()
            words = [w.capitalize() for w in re.split(r"[._+-]+", self.owner_email.split("@")[0]) if w.isalpha()]
            return name or " ".join(words) or self.owner_email.split("@")[0] or "the owner"
        return str(self.wld("owner.name"))

    @property
    def real_send_domains(self) -> list[str]:
        """Real-inbox mode: the domains replies may go to (config/inbox.toml) plus the owner's own."""
        own = self.owner_email.rsplit("@", 1)[1] if "@" in self.owner_email else ""
        listed = [str(d).strip().lower() for d in self.inb("real.allowed_domains", []) or []]
        return sorted({d for d in [*listed, own] if d})

    @property
    def timezone(self) -> str:
        return str(self.wld("owner.timezone", "UTC"))

    @property
    def host(self) -> str:
        return str(self.wld("sandbox.host", "127.0.0.1"))

    @property
    def sandbox_domains(self) -> list[str]:
        return [d.lower() for d in self.wld("sandbox.domains", [])]

    @property
    def contacts(self) -> list[dict]:
        if self.real:  # the sandbox's fictional contacts mean nothing in a real mailbox
            return list(self.inbox.get("contacts", []))
        return list(self.world.get("contacts", []))

    def port(self, name: str) -> int:
        env = os.environ.get(f"LEASH_{name.upper()}_PORT")
        base = int(env) if env else int(self.wld(f"sandbox.{name}_port"))
        return base + self.port_offset

    def secret_values(self) -> list[str]:
        """Values of secret-looking environment variables, so DLP can stop them leaving."""
        out = []
        for key, value in os.environ.items():
            if value and len(value) >= 12 and key.upper().endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")):
                out.append(value)
        return out
