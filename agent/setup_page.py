"""The setup page on the home network (http://<box>:8090 on the bench).

Three steps, all on one page:
1. Find the camera: scan the network for RTSP/ONVIF cameras.
2. Log in: the camera's user and password are checked against the camera
   and kept only on this box. The password is never shown again.
3. Pair: shows the claim code to type into KoiKeep.

Only private addresses may use it. Every form carries a token held in
memory, so another website can't post to it from your browser. JSON
endpoints under /api/ serve the koikeep-camera CLI from localhost only.
"""
from __future__ import annotations

import html
import json
import logging
import secrets
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from . import camera as cam
from .box import Box
from .config import Config
from .store import CameraSettings

log = logging.getLogger("koikeep.setup")

MAX_FORM = 4096
CSS = """
body{font-family:system-ui,-apple-system,sans-serif;max-width:560px;margin:24px auto;padding:0 16px;
color:#1d2a24;background:#f6f8f5}h1{font-size:22px}h2{font-size:17px;margin-top:28px}
.card{background:#fff;border:1px solid #d9e2dc;border-radius:10px;padding:14px 16px;margin:12px 0}
.ok{color:#1f7a4d}.bad{color:#b42318}label{display:block;margin:10px 0 4px;font-weight:600}
input,select{width:100%;padding:9px;border:1px solid #c5d0c9;border-radius:8px;font-size:16px;box-sizing:border-box}
button{margin-top:12px;padding:10px 16px;border:0;border-radius:8px;background:#1f6f5c;color:#fff;font-size:16px}
.code{font-size:34px;letter-spacing:4px;font-weight:700;font-family:ui-monospace,monospace}
small{color:#5b6b62}
"""


class SetupHandler(BaseHTTPRequestHandler):
    box: Box
    config: Config
    token: str
    scan_results: list[str] = []
    message: Optional[tuple[str, str]] = None
    lock = threading.Lock()

    server_version = "KoiKeepCamera"
    sys_version = ""

    def log_message(self, fmt: str, *args) -> None:  # requests aren't logged (forms carry a password)
        pass

    # -- helpers -------------------------------------------------------------------

    def _client_allowed(self) -> bool:
        return cam.is_private(self.client_address[0])

    def _is_local(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _send(self, status: int, body: str, content_type: str = "text/html; charset=utf-8") -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload), "application/json")

    def _redirect(self) -> None:
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _form(self) -> Optional[dict[str, str]]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_FORM:
            return None
        fields = urllib.parse.parse_qs(self.rfile.read(length).decode(errors="ignore"), keep_blank_values=True)
        form = {k: v[0] for k, v in fields.items()}
        if not secrets.compare_digest(form.get("t", ""), self.token):
            return None
        return form

    # -- routes ----------------------------------------------------------------------

    def do_GET(self) -> None:
        if not self._client_allowed():
            return self._send(403, "Forbidden", "text/plain")
        if self.path == "/api/status" and self._is_local():
            return self._json(200, self.box.status())
        if self.path != "/":
            return self._send(404, "Not found", "text/plain")
        self._send(200, self._page())

    def do_POST(self) -> None:
        if not self._client_allowed():
            return self._send(403, "Forbidden", "text/plain")
        if self.path.startswith("/api/") and self._is_local():
            return self._api()
        form = self._form()
        if form is None:
            return self._send(400, "Reload the page and try again.", "text/plain")
        cls = type(self)
        if self.path == "/find":
            with cls.lock:
                cls.scan_results = cam.scan_rtsp(cam.local_ipv4())
            cls.message = ("ok", f"Found {len(cls.scan_results)} camera(s).") if cls.scan_results else (
                "bad", "No camera found. Check it's powered and on the same network.")
        elif self.path == "/camera":
            self._save_camera(form)
        elif self.path == "/pair":
            result = self.box.pairer.start()
            if result.get("state") == "failed":
                cls.message = ("bad", result.get("error") or "Pairing failed")
        else:
            return self._send(404, "Not found", "text/plain")
        self._redirect()

    def _save_camera(self, form: dict[str, str]) -> None:
        cls = type(self)
        host = form.get("host", "").strip()
        user = form.get("user", "").strip()[:64]
        password = form.get("password", "")[:128]
        stream = 1 if form.get("stream") == "1" else 0
        if not cam.is_private(host) or not user or not password:
            cls.message = ("bad", "Choose a camera and enter its user and password.")
            return
        result = cam.check_login(self.config.ffprobe_bin, host, user, password, stream, self.config.runtime_dir)
        if result == "ok":
            self.box.set_camera(CameraSettings(host=host, user=user, password=password, stream=stream))
            cls.message = ("ok", "Camera login works. It's saved on this box only.")
            log.info("camera set to %s (stream %d)", host, stream)
        elif result == "bad_login":
            cls.message = ("bad", "The camera refused that user or password.")
        else:
            cls.message = ("bad", "The camera didn't answer. Check its address.")

    def _api(self) -> None:
        if self.path == "/api/pair":
            return self._json(200, self.box.pairer.start())
        if self.path == "/api/unpair":
            self.box.unpair()
            return self._json(200, {"paired": False})
        self._json(404, {"error": "not found"})

    # -- the page --------------------------------------------------------------------

    def _page(self) -> str:
        s = self.box.status()
        cls = type(self)
        esc = html.escape
        t = esc(self.token)
        parts = [f"<!doctype html><html><head><meta charset='utf-8'>"
                 f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
                 f"<title>KoiKeep camera box</title><style>{CSS}</style></head><body>",
                 "<h1>KoiKeep camera box</h1>"]
        if cls.message:
            kind, text = cls.message
            parts.append(f"<div class='card {kind}'>{esc(text)}</div>")
            cls.message = None

        # 1. camera
        parts.append("<h2>1. Camera</h2><div class='card'>")
        current = s["camera"]
        if current:
            state = "<span class='ok'>reachable</span>" if s["camera_reachable"] else "<span class='bad'>not answering</span>"
            parts.append(f"<p>Saved: <b>{esc(current['host'])}</b> ({state}), "
                         f"{'main stream (1080p)' if current['stream'] == 0 else 'substream'}.</p>")
        parts.append(f"<form method='post' action='/find'><input type='hidden' name='t' value='{t}'>"
                     "<button>Find cameras on this network</button></form>")
        hosts = list(cls.scan_results) or ([current["host"]] if current else [])
        if hosts:
            options = "".join(f"<option value='{esc(h)}'>{esc(h)}</option>" for h in hosts)
            parts.append(
                f"<form method='post' action='/camera' autocomplete='off'><input type='hidden' name='t' value='{t}'>"
                f"<label>Camera</label><select name='host'>{options}</select>"
                f"<label>User</label><input name='user' value='{esc(current['user'] if current else 'admin')}'>"
                "<label>Password</label><input name='password' type='password'>"
                "<label>Stream</label><select name='stream'><option value='0'>Main (1080p)</option>"
                "<option value='1'>Substream</option></select>"
                "<button>Check and save</button>"
                "<p><small>The password is checked with the camera and stored only on this box.</small></p></form>")
        parts.append("</div>")

        # 2. pairing
        parts.append("<h2>2. Connect to KoiKeep</h2><div class='card'>")
        pairing = s["pairing"]
        if s["paired"]:
            parts.append("<p class='ok'>Connected to a KoiKeep account.</p>")
        elif pairing["state"] == "waiting":
            parts.append(f"<p>In KoiKeep: <b>My Pond → Camera → Add a camera box</b>, then type this code. "
                         "You don't need to type the dash.</p>"
                         f"<p class='code'>{esc(pairing['claim_code'] or '')}</p>"
                         "<p><small>The code works for 10 minutes. Reload this page after entering it.</small></p>")
        else:
            if pairing.get("error"):
                parts.append(f"<p class='bad'>{esc(pairing['error'])}</p>")
            disabled = "" if current else " disabled"
            parts.append(f"<form method='post' action='/pair'><input type='hidden' name='t' value='{t}'>"
                         f"<button{disabled}>Get a pairing code</button></form>")
        parts.append("</div>")

        # 3. status
        parts.append("<h2>Status</h2><div class='card'><small>"
                     f"Agent {esc(s['agent_version'])} · home viewing {'on' if s['home_viewing'] else 'off'} · "
                     f"{'streaming to KoiKeep' if s['streaming'] else 'not streaming'} · "
                     f"last check-in {esc(str(s['last_ok_seconds_ago'])) + ' s ago' if s['last_ok_seconds_ago'] is not None else 'never'}"
                     "</small></div></body></html>")
        return "".join(parts)


def serve(box: Box, config: Config) -> ThreadingHTTPServer:
    handler = type("Handler", (SetupHandler,), {"box": box, "config": config, "token": secrets.token_urlsafe(24),
                                                "scan_results": [], "message": None})
    server = ThreadingHTTPServer(("0.0.0.0", config.setup_port), handler)
    threading.Thread(target=server.serve_forever, name="setup-page", daemon=True).start()
    log.info("setup page on port %d", config.setup_port)
    return server
