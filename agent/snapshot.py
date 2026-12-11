"""One still from the camera.

- For KoiKeep's Home tile: 640 px wide JPEG, at most 300 KB (the API's limit).
- On request from the iPhone app (full=True): up to 1920 px wide, never
  upscaled, at most 1.5 MB.
"""
from __future__ import annotations

import subprocess
from typing import Optional

MAX_BYTES = 300 * 1024
FULL_WIDTH = 1920
FULL_MAX_BYTES = 1536 * 1024


def grab(ffmpeg: str, source: str, timeout: float = 25.0, full: bool = False) -> Optional[bytes]:
    # The comma inside min() is escaped: unescaped, it would split the filter graph.
    scale = f"scale=w=min({FULL_WIDTH}\\,iw):h=-2" if full else "scale=640:-2"
    limit = FULL_MAX_BYTES if full else MAX_BYTES
    for quality in (5, 9, 14):
        try:
            result = subprocess.run(
                [ffmpeg, "-nostdin", "-v", "error", "-rtsp_transport", "tcp", "-timeout", "8000000",
                 "-i", source, "-frames:v", "1", "-vf", scale, "-q:v", str(quality),
                 "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                capture_output=True, timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        image = result.stdout
        if result.returncode != 0 or not image.startswith(b"\xff\xd8\xff"):
            return None
        if len(image) <= limit:
            return image
    return None
