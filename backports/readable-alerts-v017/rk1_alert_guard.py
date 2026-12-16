"""Pytest bootstrap for the offline, throwaway v0.17 package."""

import os
import sys
from pathlib import Path

lab = Path(__file__).resolve().parents[1]
assert Path.home() == lab / "home"
os.environ.update(
    HERMES_HOME=str(lab / "profile"),
    TMPDIR=str(lab / "tmp"),
    XDG_CACHE_HOME=str(lab / "tmp"),
    XDG_CONFIG_HOME=str(lab / "profile"),
)


def offline(event, args):
    if event in {
        "socket.connect", "socket.bind", "socket.getaddrinfo", "socket.getnameinfo",
        "socket.gethostbyname", "socket.gethostbyaddr", "socket.sendto",
    }:
        raise AssertionError(f"Network operation attempted: {event}")


sys.addaudithook(offline)
