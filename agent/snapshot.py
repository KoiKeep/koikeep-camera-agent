"""One still from the camera for KoiKeep's Home tile: 640 px wide JPEG, at
most 300 KB (the API's limit)."""
from __future__ import annotations

import subprocess
from typing import Optional

MAX_BYTES = 300 * 1024


def grab(ffmpeg: str, source: str, timeout: float = 25.0) -> Optional[bytes]:
    for quality in (5, 9, 14):
        try:
            result = subprocess.run(
                [ffmpeg, "-nostdin", "-v", "error", "-rtsp_transport", "tcp", "-timeout", "8000000",
                 "-i", source, "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", str(quality),
                 "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                capture_output=True, timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        image = result.stdout
        if result.returncode != 0 or not image.startswith(b"\xff\xd8\xff"):
            return None
        if len(image) <= MAX_BYTES:
            return image
    return None
