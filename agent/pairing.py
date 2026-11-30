"""Pairing the box with a KoiKeep account (the feeder's V0.5 protocol).

1. A random proof is kept in memory; only its SHA-256 goes to
   POST /v1/camera-device/pairings, which answers with a claim code
   (shown on the setup page) and a 10-minute window.
2. Every 3 s the box asks POST /v1/camera-device/pairings/{id}/complete with
   the proof: 202 until the owner types the code in KoiKeep, then 200 with
   the credential and camera id. A lost reply is safe: asking again gets a
   fresh credential.
3. The credential is saved (0600) and used from the next exchange.

Proofs, codes and credentials are never logged.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import threading
import time
from typing import Callable, Optional

from . import __version__
from .api import Api, ApiError
from .store import Pairing, Store

log = logging.getLogger("koikeep.pairing")

COMPLETE_EVERY = 3.0
GRACE_AFTER_EXPIRY = 60.0


class Pairer:
    def __init__(self, api: Api, store: Store, on_paired: Callable[[Pairing], None],
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.api = api
        self.store = store
        self.on_paired = on_paired
        self.sleep = sleep
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self.state = "idle"  # idle | waiting | paired | expired | failed
        self.claim_code: Optional[str] = None
        self.expires_at: Optional[str] = None
        self.error: Optional[str] = None

    def status(self) -> dict:
        return {"state": self.state, "claim_code": self.claim_code if self.state == "waiting" else None,
                "expires_at": self.expires_at if self.state == "waiting" else None, "error": self.error}

    def start(self) -> dict:
        with self._lock:
            if self.store.pairing() is not None:
                return {"state": "paired"}
            if self.state == "waiting":
                return self.status()
            proof = secrets.token_urlsafe(32)
            try:
                response = self.api.request("POST", "/v1/camera-device/pairings", {
                    "proof_sha256": hashlib.sha256(proof.encode()).hexdigest(),
                    "agent_version": __version__,
                })
            except ApiError as err:
                self.state, self.error = "failed", f"KoiKeep unreachable ({err})"
                return self.status()
            if response.status != 201:
                self.state = "failed"
                self.error = "Too many attempts; wait 10 minutes" if response.status == 429 else f"HTTP {response.status}"
                return self.status()
            body = response.body
            self.state, self.error = "waiting", None
            self.claim_code, self.expires_at = body["claim_code"], body["expires_at"]
            self._cancel.clear()
            threading.Thread(target=self._complete, args=(body["pairing_id"], proof, time.monotonic() + 600),
                             name="pairing", daemon=True).start()
            log.info("pairing opened; waiting for the code to be entered in KoiKeep")
            return self.status()

    def cancel(self) -> None:
        self._cancel.set()

    def _complete(self, pairing_id: str, proof: str, deadline: float) -> None:
        while not self._cancel.is_set() and time.monotonic() < deadline + GRACE_AFTER_EXPIRY:
            try:
                response = self.api.request("POST", f"/v1/camera-device/pairings/{pairing_id}/complete", {"proof": proof})
            except ApiError:
                self.sleep(COMPLETE_EVERY)
                continue
            if response.status == 200:
                pairing = Pairing(response.body["credential"], response.body["camera_id"])
                self.store.save_pairing(pairing)
                self.state = "paired"
                log.info("paired as camera %s", pairing.camera_id)
                self.on_paired(pairing)
                return
            if response.status in (404, 410):
                self.state = "expired" if response.status == 410 else "failed"
                self.error = "The code expired" if response.status == 410 else "Pairing was refused"
                return
            self.sleep(COMPLETE_EVERY)
        if self.state == "waiting":
            self.state, self.error = "expired", "The code expired"
