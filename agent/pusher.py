"""Pushing the camera to Cloudflare Stream while a remote session is open.

FFmpeg copies the camera's H.264 (no re-encoding, no audio) from RTSP to
RTMPS. Two lessons from the 2026-11-29 bench are built in:

- FFmpeg can hang rather than exit when the camera restarts its encoder or
  changes address. Its -progress output is watched: no new video for
  STALL_SECONDS and it's killed and started again (up to MAX_RESTARTS per
  session), after asking the caller where the camera is now.
- FFmpeg pushing over RTMPS doesn't always exit on SIGTERM. Stopping sends
  SIGTERM, waits KILL_AFTER seconds, then SIGKILL.

The camera's address (with its login) reaches FFmpeg in a private file
(source.py), not on the command line. The ingest URL and key are still on
FFmpeg's command line, as FFmpeg can't read an output address from a file;
they are never logged.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import time
from typing import Callable, Optional

from . import source as src
from .camera import redact

log = logging.getLogger("koikeep.pusher")

STARTUP_GRACE = 15.0
STALL_SECONDS = 8.0
KILL_AFTER = 3.0
MAX_RESTARTS = 3


def read_out_time_us(progress_path: str) -> Optional[int]:
    """The last out_time_us FFmpeg wrote to its -progress file."""
    try:
        with open(progress_path, encoding="ascii", errors="ignore") as f:
            text = f.read()
    except OSError:
        return None
    value = None
    for line in text.splitlines():
        if line.startswith("out_time_us="):
            try:
                value = int(line.split("=", 1)[1])
            except ValueError:
                pass
    return value


def push_command(ffmpeg: str, inputs: list[str], destination: str, progress_path: str) -> list[str]:
    return [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", *inputs,
        "-map", "0:v:0", "-c:v", "copy", "-an",
        "-f", "flv", "-progress", progress_path, "-stats_period", "2",
        destination,
    ]


class Pusher:
    def __init__(self, ffmpeg: str, runtime_dir: str, clock: Callable[[], float] = time.monotonic,
                 spawn: Callable[..., subprocess.Popen] = subprocess.Popen) -> None:
        self.ffmpeg = ffmpeg
        self.progress_path = os.path.join(runtime_dir, "push-progress")
        self.source_path = os.path.join(runtime_dir, "push.ffconcat")
        self.clock = clock
        self.spawn = spawn
        self.proc: Optional[subprocess.Popen] = None
        self.session_id: Optional[str] = None
        self.restarts = 0
        self.gave_up = False
        self._source: Optional[str] = None
        self._destination: Optional[str] = None
        self._started_at = 0.0
        self._last_progress = 0.0
        self._last_out_time: Optional[int] = None

    @property
    def streaming(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, session_id: str, source: str, rtmps_url: str, stream_key: str) -> None:
        if self.session_id == session_id and (self.streaming or self.gave_up):
            return
        self.stop("new session")
        self.session_id = session_id
        self.restarts = 0
        self.gave_up = False
        self._source = source
        self._destination = rtmps_url.rstrip("/") + "/" + stream_key
        self._launch()
        log.info("pushing to Stream for session %s", session_id)

    def _launch(self) -> None:
        try:
            os.unlink(self.progress_path)
        except FileNotFoundError:
            pass
        assert self._source and self._destination
        self.proc = self.spawn(
            push_command(self.ffmpeg, src.input_args(self._source, self.source_path, 5_000_000),
                         self._destination, self.progress_path),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        self._started_at = self._last_progress = self.clock()
        self._last_out_time = None

    def stop(self, reason: str) -> None:
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=KILL_AFTER)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=KILL_AFTER)
            log.info("stopped pushing (%s)", reason)
        if reason != "restart":
            self.session_id = None
            self._source = self._destination = None
            src.remove(self.source_path)

    def check(self, relocate: Callable[[], Optional[str]]) -> Optional[str]:
        """Call often while a session is open. Restarts a dead or stalled push.
        `relocate` returns a new RTSP source when the camera has moved, else None.
        Returns why it restarted (or gave up), or None if all is well."""
        if self.session_id is None or self.gave_up:
            return None
        now = self.clock()
        problem = None
        if self.proc is None or self.proc.poll() is not None:
            err = b""
            if self.proc is not None and self.proc.stderr is not None:
                try:
                    err = self.proc.stderr.read() or b""
                except OSError:
                    pass
            problem = "ffmpeg exited" + (f": {redact(err.decode(errors='ignore').strip())[-200:]}" if err else "")
        else:
            out_time = read_out_time_us(self.progress_path)
            if out_time is not None and out_time != self._last_out_time:
                self._last_out_time = out_time
                self._last_progress = now
            elif now - self._started_at > STARTUP_GRACE and now - self._last_progress > STALL_SECONDS:
                problem = f"no new video for {now - self._last_progress:.0f} s"
        if problem is None:
            return None

        if self.restarts >= MAX_RESTARTS:
            self.stop("restart")
            self.gave_up = True
            log.error("push for session %s gave up after %d restarts (%s)", self.session_id, self.restarts, problem)
            return f"gave up: {problem}"
        self.restarts += 1
        self.stop("restart")
        moved = relocate()
        if moved:
            self._source = moved
        log.warning("restarting push (%s), attempt %d", problem, self.restarts)
        self._launch()
        return problem
