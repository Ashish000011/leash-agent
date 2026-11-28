"""Runs Radicale, a real CalDAV server, as the sandbox calendar.

Radicale is a separate open-source server (pip install radicale). We start it
as a subprocess bound to 127.0.0.1 with its storage under runtime/calendar.
The agent talks to it over plain CalDAV/HTTP, the same protocol a real
calendar client uses.
"""
from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path


def wait_for_port(host: str, port: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def port_in_use(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


class RadicaleServer:
    def __init__(self, storage: Path, host: str, port: int, log_file: Path):
        self.storage = Path(storage)
        self.host, self.port = host, port
        self.log_file = Path(log_file)
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        if port_in_use(self.host, self.port):
            raise RuntimeError(f"port {self.port} is already in use (is another `leash up` running?)")
        self.storage.mkdir(parents=True, exist_ok=True)
        ini = self.storage.parent / "radicale.ini"
        ini.write_text(
            "[server]\n"
            f"hosts = {self.host}:{self.port}\n"
            "[auth]\n"
            "type = none\n"
            "[rights]\n"
            "type = owner_only\n"
            "[storage]\n"
            f"filesystem_folder = {self.storage.as_posix()}\n"
            "[web]\n"
            "type = none\n"
            "[logging]\n"
            "level = warning\n",
            encoding="utf-8",
        )
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_file, "ab")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen([sys.executable, "-m", "radicale", "--config", str(ini)],
                                     stdout=log, stderr=log, stdin=subprocess.DEVNULL, creationflags=flags)
        if not wait_for_port(self.host, self.port, 20):
            self.stop()
            raise RuntimeError(f"Radicale did not start on {self.host}:{self.port}; see {self.log_file}")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
