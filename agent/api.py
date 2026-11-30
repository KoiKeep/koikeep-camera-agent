"""A small JSON client for the KoiKeep API (standard library only).

The Authorization header and response bodies that carry secrets are never
logged.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Optional

TIMEOUT = 15.0


class ApiError(Exception):
    """No usable answer (network down, server error)."""


class Response:
    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self.body = body

    @property
    def code(self) -> Optional[str]:
        detail = self.body.get("detail") if isinstance(self.body, dict) else None
        return detail.get("code") if isinstance(detail, dict) else None


class Api:
    def __init__(self, base_url: str, user_agent: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent

    def request(self, method: str, path: str, body: Any = None, credential: Optional[str] = None,
                raw: Optional[bytes] = None, content_type: str = "application/json") -> Response:
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = content_type
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return Response(resp.status, _json(resp.read()))
        except urllib.error.HTTPError as err:
            status, payload = err.code, _json(err.read())
            if status >= 500:
                raise ApiError(f"HTTP {status}") from None
            return Response(status, payload)
        except (urllib.error.URLError, OSError, TimeoutError) as err:
            raise ApiError(type(err).__name__) from None


def _json(data: bytes) -> Any:
    try:
        return json.loads(data or b"null")
    except ValueError:
        return None
