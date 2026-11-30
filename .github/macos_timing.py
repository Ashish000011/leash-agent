"""Temporary CI diagnostic: how long each start-up step of the sandbox takes on this machine.

The sandbox servers hung at start-up on GitHub's macOS runners. This prints the time of each
host-name lookup they make, and of each server start with and without Leash's fixes.
"""
import platform
import smtplib
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def timed(label, fn):
    t = time.monotonic()
    try:
        out = fn()
    except Exception as e:  # noqa: BLE001 - a diagnostic reports every failure
        out = f"ERROR {e!r}"
    print(f"{time.monotonic() - t:7.2f} s  {label}: {str(out)[:150]}", flush=True)


timed("gethostname()", socket.gethostname)
timed("getfqdn()", socket.getfqdn)
timed("getfqdn() again", socket.getfqdn)
timed("getfqdn('127.0.0.1')", lambda: socket.getfqdn("127.0.0.1"))
timed("gethostbyaddr('127.0.0.1')", lambda: socket.gethostbyaddr("127.0.0.1"))
timed("platform.platform()", platform.platform)

from radicale import utils  # noqa: E402

timed("radicale user_groups_as_string()", utils.user_groups_as_string)
timed("radicale packages_version()", utils.packages_version)


def listening(port, limit=90.0):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return "listening"
        except OSError:
            time.sleep(0.1)
    return f"NOT listening after {limit:.0f} s"


def radicale(module, port):
    d = Path(tempfile.mkdtemp())
    ini = d / "radicale.ini"
    ini.write_text(f"[server]\nhosts = 127.0.0.1:{port}\n[auth]\ntype = none\n"
                   f"[storage]\nfilesystem_folder = {(d / 'cal').as_posix()}\n[web]\ntype = none\n")
    proc = subprocess.Popen([sys.executable, "-m", module, "--config", str(ini)])
    try:
        return listening(port)
    finally:
        proc.terminate()
        proc.wait(10)


timed("python -m radicale, until it listens", lambda: radicale("radicale", 5991))
timed("python -m leash.sandbox.radicale_main, until it listens", lambda: radicale("leash.sandbox.radicale_main", 5992))

from aiosmtpd.controller import Controller  # noqa: E402
from aiosmtpd.handlers import Sink  # noqa: E402


def smtp_start(port, **kw):
    c = Controller(Sink(), hostname="127.0.0.1", port=port, ready_timeout=120, **kw)
    c.start()
    c.stop()
    return "started"


timed("aiosmtpd start, default server name", lambda: smtp_start(5993))
timed("aiosmtpd start, server_hostname='localhost'", lambda: smtp_start(5994, server_hostname="localhost"))

server = Controller(Sink(), hostname="127.0.0.1", port=5995, server_hostname="localhost")
server.start()
timed("smtplib.SMTP(), default local name", lambda: smtplib.SMTP("127.0.0.1", 5995, timeout=60).quit())
timed("smtplib.SMTP(local_hostname='localhost')",
      lambda: smtplib.SMTP("127.0.0.1", 5995, timeout=60, local_hostname="localhost").quit())
server.stop()

from http.server import HTTPServer, BaseHTTPRequestHandler  # noqa: E402

timed("http.server bind on 127.0.0.1 (the dashboard's)",
      lambda: HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler).server_close())
