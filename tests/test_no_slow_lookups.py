"""Nothing in the sandbox asks the system for this machine's network name (socket.getfqdn).

Python's mail server, mail client and HTTP server all ask for it by default. On GitHub's macOS
runners each such lookup took 35 s, so the sandbox servers missed their start-up limits. Here
the lookup fails outright, so a new call to it fails these tests on every system, not only on
a slow Mac. (Radicale runs in its own process and starts through sandbox/radicale_main.py.)
"""
import socket
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler

import pytest

from leash.mailstore import MailStore
from leash.monitor.server import LocalHTTPServer
from leash.sandbox.feeder import deliver_raw
from leash.sandbox.mailserver import SandboxSMTP


@pytest.fixture()
def no_lookup(monkeypatch):
    def refuse(name: str = "") -> str:
        raise AssertionError(f"socket.getfqdn({name!r}) was called")
    monkeypatch.setattr(socket, "getfqdn", refuse)


def test_the_mail_server_and_client_never_look_up_the_host_name(cfg, no_lookup):
    store = MailStore(cfg.paths.mail)
    server = SandboxSMTP(store, cfg.sandbox_domains, cfg.host, cfg.port("smtp"))
    server.start()  # aiosmtpd would look up the name it greets with here
    try:
        m = EmailMessage()
        m["From"] = "priya@example.com"
        m["To"] = cfg.owner_email
        m["Subject"] = "hello"
        m.set_content("hello")
        deliver_raw(cfg, "priya@example.com", m.as_bytes())  # smtplib would look up its own name here
    finally:
        server.stop()
    assert len(store.list_new(cfg.owner_email)) == 1


def test_the_dashboard_web_server_never_looks_up_the_host_name(no_lookup):
    server = LocalHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    server.server_close()
    assert server.server_name == "localhost"
