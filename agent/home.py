"""Viewing at home: MediaMTX serves the camera as low-latency HLS on the LAN.

- One path, named after the camera's KoiKeep id. MediaMTX only reads the
  camera while someone watches (sourceOnDemand), so the box's Wi-Fi is quiet
  the rest of the time.
- Every request needs a JWT signed by the KoiKeep API (POST
  /v1/cameras/{id}/local-token), checked against the API's public key at
  /v1/camera-device/jwks.json. The app sends it as Authorization: Bearer.
- Only HLS is on. RTSP, RTMP, WebRTC, SRT, the control API, metrics and
  playback are off.

The config holds the camera's login, so it's written 0600 into the state
directory and never logged.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from typing import Optional

from .store import write_private

log = logging.getLogger("koikeep.home")


def render_config(camera_id: str, source: str, hls_port: int, jwks_url: str) -> str:
    q = json.dumps  # a JSON string is a valid YAML scalar, quoting included
    return "\n".join([
        "logLevel: warn",
        "logDestinations: [stdout]",
        "authMethod: jwt",
        f"authJWTJWKS: {q(jwks_url)}",
        "authJWTClaimKey: mediamtx_permissions",
        "api: false",
        "metrics: false",
        "pprof: false",
        "playback: false",
        "rtsp: false",
        "rtmp: false",
        "webrtc: false",
        "srt: false",
        "hls: true",
        f"hlsAddress: {q(':' + str(int(hls_port)))}",
        "hlsVariant: lowLatency",
        "hlsAlwaysRemux: false",
        "paths:",
        f"  {q(camera_id)}:",
        f"    source: {q(source)}",
        "    sourceOnDemand: true",
        "    sourceOnDemandStartTimeout: 15s",
        "    sourceOnDemandCloseAfter: 20s",
        "    rtspTransport: tcp",
        "",
    ])


class HomeServer:
    def __init__(self, binary: str, state_dir: str, hls_port: int, jwks_url: str) -> None:
        self.binary = binary
        self.config_path = os.path.join(state_dir, "mediamtx.yml")
        self.hls_port = hls_port
        self.jwks_url = jwks_url
        self.proc: Optional[subprocess.Popen] = None
        self._current: Optional[str] = None

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def ensure(self, camera_id: str, source: str) -> None:
        """Run MediaMTX for this camera and source; restart it if either changed or it died."""
        config = render_config(camera_id, source, self.hls_port, self.jwks_url)
        if config == self._current and self.running:
            return
        if self.proc is not None and not self.running:
            log.warning("MediaMTX exited with %s; starting it again", self.proc.returncode)
        self.stop()
        write_private(self.config_path, config)
        self._current = config
        self.proc = subprocess.Popen([self.binary, self.config_path], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log.info("home viewing on port %d", self.hls_port)

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        self._current = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
