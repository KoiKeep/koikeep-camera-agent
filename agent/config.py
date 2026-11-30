"""Settings from /etc/koikeep-camera/agent.conf (KEY=value lines).

Nothing secret lives here: the box's credential and the camera's login are
in the state directory, written by the agent itself.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

CONF_PATH = "/etc/koikeep-camera/agent.conf"


@dataclass(frozen=True)
class Config:
    api_url: str
    state_dir: str = "/var/lib/koikeep-camera"
    runtime_dir: str = "/run/koikeep-camera"
    setup_port: int = 8090
    hls_port: int = 8888
    mediamtx_bin: str = "/opt/koikeep-camera/mediamtx/mediamtx"
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"

    @property
    def credential_path(self) -> str:
        return os.path.join(self.state_dir, "credential")

    @property
    def camera_path(self) -> str:
        return os.path.join(self.state_dir, "camera.json")


def parse(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip().upper()] = value.strip().strip("'\"")
    return values


def load(path: str = CONF_PATH) -> Config:
    with open(path, encoding="utf-8") as f:
        values = parse(f.read())
    if not values.get("API_URL"):
        raise SystemExit(f"API_URL is missing from {path}")
    return Config(
        api_url=values["API_URL"].rstrip("/"),
        state_dir=values.get("STATE_DIR", Config.state_dir),
        runtime_dir=values.get("RUNTIME_DIR", Config.runtime_dir),
        setup_port=int(values.get("SETUP_PORT", Config.setup_port)),
        hls_port=int(values.get("HLS_PORT", Config.hls_port)),
        mediamtx_bin=values.get("MEDIAMTX_BIN", Config.mediamtx_bin),
        ffmpeg_bin=values.get("FFMPEG_BIN", Config.ffmpeg_bin),
        ffprobe_bin=values.get("FFPROBE_BIN", Config.ffprobe_bin),
    )
