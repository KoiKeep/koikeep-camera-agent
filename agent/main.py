"""Entry point: python3 -m agent.main (systemd runs it as koikeep-camera)."""
from __future__ import annotations

import logging
import os
import signal
import sys

from . import __version__
from .api import Api
from .box import Box
from .config import load
from .home import HomeServer
from .pusher import Pusher
from .sdnotify import notify
from .setup_page import serve
from .store import Store


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(name)s: %(message)s")
    config = load(os.environ.get("KOIKEEP_CAMERA_CONF", "/etc/koikeep-camera/agent.conf"))
    os.makedirs(config.runtime_dir, exist_ok=True)
    api = Api(config.api_url, f"koikeep-camera-agent/{__version__}")
    box = Box(
        config,
        Store(config.credential_path, config.camera_path),
        api,
        Pusher(config.ffmpeg_bin, config.runtime_dir),
        HomeServer(config.mediamtx_bin, config.state_dir, config.hls_port,
                   f"{config.api_url}/v1/camera-device/jwks.json"),
        heartbeat=lambda: notify("WATCHDOG=1"),
    )
    server = serve(box, config)

    def shutdown(*_):
        box.stop()
        server.shutdown()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    logging.getLogger("koikeep").info("agent %s starting; API %s", __version__, config.api_url)
    notify("READY=1")
    box.run()


if __name__ == "__main__":
    main()
