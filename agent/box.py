"""The box's main loop: check in with KoiKeep, serve home viewing, push to
Stream while a remote session is open, and keep a fresh snapshot.

Each turn:
1. Make sure the camera is where we think it is (follow its MAC if it moved)
   and that MediaMTX serves it for home viewing.
2. Exchange with the API: report health and the LAN address; learn whether a
   remote session is open (and get the ingest details).
3. Start or stop the push to match. A push in progress is watched for stalls.
   If the API can't be reached for DEAD_MAN_SECONDS, the push stops: the box
   never streams (and costs money) on its own.
4. Upload a snapshot once an hour and after each remote session.
5. Answer a snapshot request (0.4.0): the iPhone app can't capture the video
   on screen, so it asks KoiKeep, which passes the request on at the next
   exchange. The box grabs a full-quality frame (even while pushing) and
   uploads it, or reports that it couldn't.

401 credential_revoked: the owner removed the camera. The box erases its
credential, stops everything and waits to be paired again. Any other 401
stops the push but keeps the credential.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Callable, Optional

from . import __version__, camera as cam, health
from .api import Api, ApiError
from .config import Config
from .home import HomeServer
from .pairing import Pairer
from .pusher import Pusher
from .snapshot import grab
from .store import CameraSettings, Pairing, Store

log = logging.getLogger("koikeep.box")

DEAD_MAN_SECONDS = 30.0
CAMERA_CHECK_EVERY = 60.0
SNAPSHOT_EVERY = 3600.0
HEALTH_EVERY = 60.0
UNPAIRED_WAIT = 5.0


class Box:
    def __init__(self, config: Config, store: Store, api: Api, pusher: Pusher, home: HomeServer,
                 clock: Callable[[], float] = time.monotonic,
                 heartbeat: Callable[[], None] = lambda: None) -> None:
        self.config = config
        self.store = store
        self.api = api
        self.pusher = pusher
        self.home = home
        self.clock = clock
        # Called after every turn of the loop. In the service it tells
        # systemd's watchdog the loop is alive; a hung loop gets restarted.
        self.heartbeat = heartbeat
        self.pairer = Pairer(api, store, self._on_paired)
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self.last_ok: Optional[float] = None
        self.last_error: Optional[str] = None
        self.camera_reachable = False
        self._camera_checked_at = -1e9
        self._snapshot_at = -1e9
        self._snapshot_due = True
        self.lan_ip: Optional[str] = None
        self._health: dict = {}
        self._health_at = -1e9
        # A snapshot request to answer, and the last few answered: the request
        # stays pending on KoiKeep until the upload lands, so the next exchange
        # may hand it over again.
        self._shot_id: Optional[str] = None
        self._shots_answered: deque = deque(maxlen=8)

    # -- status for the setup page and CLI ---------------------------------------

    def status(self) -> dict:
        pairing = self.store.pairing()
        settings = self.store.camera()
        return {
            "agent_version": __version__,
            "paired": pairing is not None,
            "camera_id": pairing.camera_id if pairing else None,
            "camera": settings.public() if settings else None,
            "camera_reachable": self.camera_reachable,
            "streaming": self.pusher.streaming,
            "home_viewing": self.home.running,
            "lan_url": self._lan_url(),
            "last_ok_seconds_ago": round(self.clock() - self.last_ok, 1) if self.last_ok else None,
            "last_error": self.last_error,
            "pairing": self.pairer.status(),
            "health": self._health_now(),
        }

    def _health_now(self) -> dict:
        now = self.clock()
        if now - self._health_at >= HEALTH_EVERY:
            self._health, self._health_at = health.snapshot(), now
        return self._health

    def _lan_url(self) -> Optional[str]:
        return f"http://{self.lan_ip}:{self.config.hls_port}" if self.lan_ip else None

    # -- camera --------------------------------------------------------------------

    def set_camera(self, settings: CameraSettings) -> None:
        if not settings.mac:
            settings.mac = cam.mac_of(settings.host)
        self.store.save_camera(settings)
        self._camera_checked_at = -1e9
        self._snapshot_due = True
        self.wake()

    def _source(self, settings: CameraSettings) -> str:
        return cam.rtsp_url(settings.host, settings.user, settings.password, settings.stream)

    def _relocate(self) -> Optional[str]:
        """Called by the pusher after a stall: is the camera somewhere else now?"""
        settings = self.store.camera()
        if settings is None:
            return None
        moved = cam.follow(settings.host, settings.mac, self.lan_ip)
        if moved and moved != settings.host:
            log.warning("camera moved from %s to %s", settings.host, moved)
            settings.host = moved
            self.store.save_camera(settings)
        return self._source(settings) if moved else None

    def _check_camera(self, pairing: Optional[Pairing]) -> Optional[CameraSettings]:
        settings = self.store.camera()
        now = self.clock()
        if settings is None:
            self.camera_reachable = False
            return None
        if now - self._camera_checked_at >= CAMERA_CHECK_EVERY:
            self._camera_checked_at = now
            self.lan_ip = cam.local_ipv4()
            where = cam.follow(settings.host, settings.mac, self.lan_ip)
            if where and where != settings.host:
                log.warning("camera moved from %s to %s", settings.host, where)
                settings.host = where
                self.store.save_camera(settings)
            if not settings.mac and where:
                settings.mac = cam.mac_of(where)
                if settings.mac:
                    self.store.save_camera(settings)
            self.camera_reachable = where is not None
        if pairing and self.camera_reachable:
            self.home.ensure(pairing.camera_id, self._source(settings))
        return settings

    # -- loop ----------------------------------------------------------------------

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stopping.set()
        self._wake.set()
        self.pusher.stop("agent stopping")
        self.home.stop()

    def run(self) -> None:
        while not self._stopping.is_set():
            try:
                delay = self.turn()
            except Exception:
                log.exception("unexpected error; carrying on")
                delay = 5.0
            self.heartbeat()
            self._wake.wait(delay)
            self._wake.clear()

    def turn(self) -> float:
        pairing = self.store.pairing()
        settings = self._check_camera(pairing)
        if pairing is None:
            self.pusher.stop("not paired")
            return UNPAIRED_WAIT

        # Watch a push in progress before anything else.
        if self.pusher.session_id is not None:
            self.pusher.check(self._relocate)

        delay = self._exchange(pairing, settings)

        if self._shot_id is not None:
            self._answer_shot(pairing, settings)

        if self.pusher.session_id is None and settings and self.camera_reachable:
            now = self.clock()
            if self._snapshot_due or now - self._snapshot_at >= SNAPSHOT_EVERY:
                self._snapshot(pairing, settings)
        return delay

    def _exchange(self, pairing: Pairing, settings: Optional[CameraSettings]) -> float:
        now = self.clock()
        report = {
            "agent_version": __version__,
            "camera_reachable": self.camera_reachable,
            "streaming": self.pusher.streaming,
            "lan_url": self._lan_url(),
            "diagnostics": {"push_restarts": self.pusher.restarts, "home_viewing": self.home.running,
                            **self._health_now()},
        }
        try:
            response = self.api.request("POST", "/v1/camera-device/exchange", report, credential=pairing.credential)
        except ApiError as err:
            self.last_error = str(err)
            self._dead_man(now)
            return 5.0

        if response.status == 401:
            self.last_error = response.code or "unauthorized"
            self.pusher.stop("credential refused")
            if response.code == "credential_revoked":
                log.error("this camera was removed from its KoiKeep account; unpairing")
                self.store.forget_pairing()
                self.home.stop()
            return 10.0
        if response.status == 429:
            return 2.0
        if response.status != 200 or not isinstance(response.body, dict):
            self.last_error = f"HTTP {response.status}"
            self._dead_man(now)
            return 5.0

        self.last_ok, self.last_error = now, None
        session = response.body.get("session")
        if session and settings and self.camera_reachable:
            self.pusher.start(session["id"], self._source(settings), session["rtmps_url"], session["stream_key"])
        elif not session and self.pusher.session_id is not None:
            self.pusher.stop("session over")
            self._snapshot_due = True
        shot = response.body.get("snapshot_request")
        if isinstance(shot, dict) and isinstance(shot.get("id"), str) and shot["id"] not in self._shots_answered:
            self._shot_id = shot["id"]
        return max(1.0, min(30.0, response.body.get("poll_after_ms", 5000) / 1000))

    def _dead_man(self, now: float) -> None:
        if self.pusher.session_id is not None and (self.last_ok is None or now - self.last_ok > DEAD_MAN_SECONDS):
            self.pusher.stop("KoiKeep unreachable")

    def _snapshot(self, pairing: Pairing, settings: CameraSettings) -> None:
        self._snapshot_at = self.clock()
        self._snapshot_due = False
        image = grab(self.config.ffmpeg_bin, self._source(settings), self.config.runtime_dir)
        if image is None:
            log.warning("couldn't take a snapshot")
            return
        try:
            response = self.api.request("POST", "/v1/camera-device/snapshot", credential=pairing.credential,
                                        raw=image, content_type="image/jpeg")
            if response.status != 200:
                log.warning("snapshot upload refused: HTTP %s", response.status)
        except ApiError as err:
            log.warning("snapshot upload failed: %s", err)

    def _answer_shot(self, pairing: Pairing, settings: Optional[CameraSettings]) -> None:
        shot_id, self._shot_id = self._shot_id, None
        self._shots_answered.append(shot_id)
        image = None
        if settings and self.camera_reachable:
            image = grab(self.config.ffmpeg_bin, self._source(settings), self.config.runtime_dir, timeout=15.0, full=True)
        try:
            if image is None:
                log.warning("couldn't take the requested snapshot")
                self.api.request("POST", f"/v1/camera-device/snapshots/{shot_id}/failed", {},
                                 credential=pairing.credential)
                return
            response = self.api.request("POST", f"/v1/camera-device/snapshots/{shot_id}", credential=pairing.credential,
                                        raw=image, content_type="image/jpeg")
            if response.status == 200:
                log.info("answered a snapshot request (%d KB)", len(image) // 1024)
            else:
                log.warning("requested snapshot refused: HTTP %s", response.status)
        except ApiError as err:
            log.warning("requested snapshot upload failed: %s", err)

    def _on_paired(self, pairing: Pairing) -> None:
        self._snapshot_due = True
        self._camera_checked_at = -1e9
        self.wake()

    def unpair(self) -> None:
        self.pusher.stop("unpaired")
        self.home.stop()
        self.store.forget_pairing()
        self.pairer.state = "idle"
