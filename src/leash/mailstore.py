"""A tiny Maildir-style mail store (one folder tree per mailbox).

    <root>/<address>/tmp/     being written
    <root>/<address>/new/     delivered, not yet seen by the agent
    <root>/<address>/cur/     claimed by the agent
    <root>/<address>/folders/<Name>/   filed ("labelled") messages

Delivery writes to tmp/ and then renames into new/, and the agent claims a
message by renaming it from new/ to cur/. Renames are atomic, so a message is
never half-written and never processed twice. If a run dies mid-message (kill
switch, crash), the message stays in cur/; the supervisor moves it back to new/.
"""
from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path

_SAFE = re.compile(r"[^a-z0-9@._+-]")


def mailbox_dirname(address: str) -> str:
    return _SAFE.sub("_", address.strip().lower())


class MailStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def box(self, address: str) -> Path:
        path = self.root / mailbox_dirname(address)
        for sub in ("tmp", "new", "cur", "folders"):
            (path / sub).mkdir(parents=True, exist_ok=True)
        return path

    def deliver(self, address: str, raw: bytes, key: str | None = None) -> str:
        box = self.box(address)
        key = key or f"{time.time_ns()}.{uuid.uuid4().hex[:8]}.eml"
        tmp = box / "tmp" / key
        with open(tmp, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, box / "new" / key)
        return key

    def list_new(self, address: str) -> list[str]:
        return sorted(p.name for p in (self.box(address) / "new").glob("*.eml"))

    def claim(self, address: str, key: str) -> bytes | None:
        box = self.box(address)
        try:
            os.replace(box / "new" / key, box / "cur" / key)
        except FileNotFoundError:
            return None  # someone else claimed it
        return (box / "cur" / key).read_bytes()

    def claimed(self, address: str) -> list[str]:
        """Messages a run has claimed (cur/) and not filed yet."""
        return sorted(p.name for p in (self.box(address) / "cur").glob("*.eml"))

    def unclaim(self, address: str, key: str) -> bool:
        """Give a claimed message back to the inbox (cur/ -> new/), for when its run died mid-message."""
        box = self.box(address)
        try:
            os.replace(box / "cur" / key, box / "new" / key)
        except FileNotFoundError:
            return False
        return True

    def read(self, address: str, key: str) -> bytes | None:
        box = self.box(address)
        for p in [box / "cur" / key, box / "new" / key, *box.glob(f"folders/*/{key}")]:
            if p.exists():
                return p.read_bytes()
        return None

    def file(self, address: str, key: str, folder: str) -> Path:
        """Move a claimed message into a named folder (reversible: just move it back)."""
        box = self.box(address)
        dest_dir = box / "folders" / re.sub(r"[^A-Za-z0-9_-]", "", folder or "Other")
        dest_dir.mkdir(parents=True, exist_ok=True)
        for src in [box / "cur" / key, *box.glob(f"folders/*/{key}")]:
            if src.exists():
                os.replace(src, dest_dir / key)
                return dest_dir / key
        raise FileNotFoundError(key)

    def all_messages(self, address: str) -> list[Path]:
        box = self.box(address)
        return sorted([*box.glob("new/*.eml"), *box.glob("cur/*.eml"), *box.glob("folders/*/*.eml")])

    def mailboxes(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(p.name for p in self.root.iterdir() if p.is_dir())
