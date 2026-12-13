"""Give FFmpeg the camera's address without putting its login on the command line.

A process's command line can be read by every user on the box (ps,
/proc/<pid>/cmdline), and the camera's RTSP address carries its username and
password. So the address goes in a small ffconcat file, readable by the
agent's user only, in the agent's private runtime folder; FFmpeg and ffprobe
get just the file's path. The RTSP options (TCP, the timeout) ride in the
file too, as the concat demuxer passes them to the camera's input.

Checked on the Zero 2 W with FFmpeg 7.1 (2026-12-12): the stream probes as
before, snapshots and a stream copy work, and a wrong password still reports
"401 Unauthorized" (the setup page's login check relies on it).
"""
from __future__ import annotations

import os

from .store import write_private

# The concat demuxer refuses URLs unless told they're safe, and only opens
# the protocols listed: the file itself, then RTSP and what it runs over.
PROTOCOLS = "file,rtsp,rtsps,rtp,tcp,udp,tls"


def _quote(text: str) -> str:
    """An ffconcat string: single quotes, a ' written as '\\''."""
    return "'" + text.replace("'", "'\\''") + "'"


def render(url: str, timeout_us: int) -> str:
    return "\n".join([
        "ffconcat version 1.0",
        f"file {_quote(url)}",
        "option rtsp_transport tcp",
        f"option timeout {int(timeout_us)}",
        "",
    ])


def input_args(url: str, path: str, timeout_us: int) -> list[str]:
    """Write the source file (mode 0600) and return FFmpeg's input arguments."""
    write_private(path, render(url, timeout_us))
    return ["-f", "concat", "-safe", "0", "-protocol_whitelist", PROTOCOLS, "-i", path]


def remove(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
