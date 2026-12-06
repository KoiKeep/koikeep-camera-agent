"""systemd notifications (READY, WATCHDOG) without any extra package.

systemd sets NOTIFY_SOCKET when the service has WatchdogSec (or Type=notify).
Outside systemd (tests, a terminal) every call does nothing.
"""
from __future__ import annotations

import os
import socket


def notify(message: str, env: "dict[str, str] | None" = None) -> bool:
    address = (env if env is not None else os.environ).get("NOTIFY_SOCKET")
    if not address:
        return False
    if address.startswith("@"):  # an abstract socket
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode("ascii"))
        return True
    except OSError:
        return False
