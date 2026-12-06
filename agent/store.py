"""What the box remembers, in its state directory (mode 0700, its own user):

- credential   cam_<key_id>.<secret> and the camera id KoiKeep gave it (JSON)
- camera.json  the camera: address, MAC, login, stream. The password never
               leaves the box and is never logged.

Writes are atomic (temp file + fsync + rename + fsync of the folder) with
mode 0600, so a power cut leaves either the old file or the new one.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass
from typing import Optional


def write_private(path: str, text: str) -> None:
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _fsync_dir(directory)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _fsync_dir(directory: str) -> None:
    """Make the rename itself survive a power cut, not just the file's bytes."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


@dataclass
class CameraSettings:
    host: str
    user: str
    password: str
    mac: str = ""
    stream: int = 0  # 0 = main (1080p), 1 = substream

    def public(self) -> dict:
        """For status pages and logs: everything but the password."""
        values = asdict(self)
        values.pop("password")
        return values


@dataclass
class Pairing:
    credential: str
    camera_id: str


class Store:
    def __init__(self, credential_path: str, camera_path: str) -> None:
        self.credential_path = credential_path
        self.camera_path = camera_path
        self._lock = threading.Lock()

    # -- credential --------------------------------------------------------------

    def pairing(self) -> Optional[Pairing]:
        try:
            with open(self.credential_path, encoding="utf-8") as f:
                data = json.load(f)
            return Pairing(data["credential"], data["camera_id"])
        except (FileNotFoundError, ValueError, KeyError):
            return None

    def save_pairing(self, pairing: Pairing) -> None:
        with self._lock:
            write_private(self.credential_path, json.dumps(asdict(pairing)))

    def forget_pairing(self) -> None:
        with self._lock:
            try:
                os.unlink(self.credential_path)
            except FileNotFoundError:
                pass

    # -- camera --------------------------------------------------------------------

    def camera(self) -> Optional[CameraSettings]:
        try:
            with open(self.camera_path, encoding="utf-8") as f:
                return CameraSettings(**json.load(f))
        except (FileNotFoundError, ValueError, TypeError):
            return None

    def save_camera(self, camera: CameraSettings) -> None:
        with self._lock:
            write_private(self.camera_path, json.dumps(asdict(camera)))
