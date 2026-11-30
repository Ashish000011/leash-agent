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


def wait_for_port(host: str, port: int, timeout: float = 15.0, alive=None) -> bool:
    """True once something listens on host:port. Gives up early if alive() says the server has exited."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            if alive is not None and not alive():
                return False
            time.sleep(0.1)
    return False


def _tail(path: Path, lines: int = 20) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "(no log)"
    return "\n".join(text.splitlines()[-lines:]) or "(the log is empty)"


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
        # radicale_main runs Radicale as `python -m radicale` would, minus a host-name lookup that is slow on some Macs
        self.proc = subprocess.Popen([sys.executable, "-m", "leash.sandbox.radicale_main", "--config", str(ini)],
                                     stdout=log, stderr=log, stdin=subprocess.DEVNULL, creationflags=flags)
        # A slow machine can take a while to start Radicale, so wait up to a minute, but stop at once if it
        # exits, and show the end of its log: without it, a failure on someone else's machine says nothing.
        if not wait_for_port(self.host, self.port, 60, alive=lambda: self.proc.poll() is None):
            code = self.proc.poll()
            self.stop()
            why = f"it exited with code {code}" if code is not None else "it did not answer within 60 s"
            raise RuntimeError(f"Radicale did not start on {self.host}:{self.port} ({why}). "
                               f"The end of its log, {self.log_file}:\n{_tail(self.log_file)}")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
