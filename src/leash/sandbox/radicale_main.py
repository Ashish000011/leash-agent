"""Starts Radicale, the sandbox calendar server, without one slow network lookup.

Python's HTTP server, which Radicale is built on, asks the system for the full network
name of the address it listens on (socket.getfqdn) as it starts, only to keep it for its
logs. On some Macs, GitHub's macOS runners among them, such a lookup can wait for a
network timeout. The sandbox listens on 127.0.0.1 only, so this launcher answers
"localhost" itself and then runs Radicale exactly as `python -m radicale` would,
with the same command-line arguments.
"""
import socket


def _local_name(name: str = "") -> str:
    return "localhost"


def main() -> None:
    socket.getfqdn = _local_name
    from radicale.__main__ import run
    run()


if __name__ == "__main__":
    main()
