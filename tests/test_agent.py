"""Camera agent tests: python3 -m unittest discover -s tests (no dependencies)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest import mock

import socket

from agent import camera as cam, health, netguard, snapshot, source
from agent.api import ApiError, Response
from agent.box import DEAD_MAN_SECONDS, Box
from agent.config import Config, parse
from agent.home import render_config
from agent.pairing import Pairer
from agent.sdnotify import notify
from agent.pusher import MAX_RESTARTS, STALL_SECONDS, STARTUP_GRACE, Pusher, push_command, read_out_time_us
from agent.setup_page import serve
from agent.store import CameraSettings, Pairing, Store

CAMERA_ID = "0b5e1d7e-0000-4000-8000-0000000000c1"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeProc:
    def __init__(self, ignore_term: bool = False) -> None:
        self.returncode = None
        self.signals: list[int] = []
        self.killed = False
        self.ignore_term = ignore_term
        self.stderr = None

    def poll(self):
        return self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)
        if not self.ignore_term:
            self.returncode = -sig

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


class FakeApi:
    def __init__(self, responses=None) -> None:
        self.responses = list(responses or [])
        self.calls = []

    def request(self, method, path, body=None, credential=None, raw=None, content_type="application/json"):
        self.calls.append((method, path, body, credential))
        answer = self.responses.pop(0) if self.responses else Response(200, {"session": None, "poll_after_ms": 5000})
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeHome:
    def __init__(self) -> None:
        self.running = False
        self.ensured = []

    def ensure(self, camera_id, source):
        self.running = True
        self.ensured.append((camera_id, source))

    def stop(self):
        self.running = False


class TestCamera(unittest.TestCase):
    def test_rtsp_url_quotes_the_login(self):
        url = cam.rtsp_url("192.168.1.13", "admin", "p&ss/w?rd", 0)
        self.assertEqual(url, "rtsp://192.168.1.13:554/user=admin&password=p%26ss%2Fw%3Frd&channel=1&stream=0.sdp?")

    def test_redact_hides_urls(self):
        text = "Error opening rtsp://192.168.1.13:554/user=admin&password=secret and rtmps://live/abc123"
        self.assertNotIn("secret", cam.redact(text))
        self.assertNotIn("abc123", cam.redact(text))

    def test_parse_arp(self):
        text = ("IP address       HW type     Flags       HW address            Mask     Device\n"
                "192.168.1.13     0x1         0x2         00:12:35:02:cc:61     *        wlan0\n"
                "192.168.1.88     0x1         0x0         00:00:00:00:00:00     *        wlan0\n")
        self.assertEqual(cam.parse_arp(text), {"192.168.1.13": "00:12:35:02:cc:61"})

    def test_private_addresses(self):
        self.assertTrue(cam.is_private("192.168.1.78"))
        self.assertTrue(cam.is_private("127.0.0.1"))
        self.assertFalse(cam.is_private("8.8.8.8"))
        self.assertFalse(cam.is_private("not an ip"))


class TestSourceFile(unittest.TestCase):
    """The camera's login must never be on a command line (ps shows those to every user)."""

    URL = "rtsp://192.168.1.13:554/user=admin&password=s3cr%27t&channel=1&stream=0.sdp?"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def test_file_is_private_and_quoted(self):
        path = os.path.join(self.dir.name, "x.ffconcat")
        args = source.input_args("rtsp://h/it's", path, 5_000_000)
        self.assertEqual(args[args.index("-i") + 1], path)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path) as f:
            text = f.read()
        self.assertIn("file 'rtsp://h/it'\\''s'", text)
        self.assertIn("option rtsp_transport tcp", text)
        self.assertIn("option timeout 5000000", text)

    def test_pusher_command_line_has_no_login_and_file_goes_at_stop(self):
        commands = []
        pusher = Pusher("ffmpeg", self.dir.name, spawn=lambda cmd, **_: commands.append(cmd) or FakeProc())
        pusher.start("s1", self.URL, "rtmps://live/", "key")
        self.assertNotIn("password", " ".join(commands[0]))
        self.assertTrue(os.path.exists(pusher.source_path))
        pusher.stop("session over")
        self.assertFalse(os.path.exists(pusher.source_path))

    def test_snapshot_command_line_has_no_login_and_file_goes(self):
        seen = []
        def run(cmd, **_):
            seen.append(cmd)
            with open(cmd[cmd.index("-i") + 1]) as f:
                self.assertIn(self.URL, f.read())
            return SimpleNamespace(returncode=0, stdout=b"\xff\xd8\xff" + b"0" * 10)
        with mock.patch("agent.snapshot.subprocess.run", side_effect=run):
            self.assertIsNotNone(snapshot.grab("ffmpeg", self.URL, self.dir.name))
        self.assertNotIn("password", " ".join(seen[0]))
        self.assertEqual(os.listdir(self.dir.name), [])

    def test_login_check_command_line_has_no_login_and_file_goes(self):
        seen = []
        def run(cmd, **_):
            seen.append(cmd)
            return SimpleNamespace(returncode=0, stdout="h264\n", stderr="")
        with mock.patch("agent.camera.subprocess.run", side_effect=run):
            self.assertEqual(cam.check_login("ffprobe", "192.168.1.13", "admin", "s3cret", 0, self.dir.name), "ok")
        self.assertNotIn("s3cret", " ".join(seen[0]))
        self.assertEqual(os.listdir(self.dir.name), [])

    def test_wrong_login_is_still_reported(self):
        failed = SimpleNamespace(returncode=1, stdout="", stderr="Server returned 401 Unauthorized (authorization failed)")
        with mock.patch("agent.camera.subprocess.run", return_value=failed):
            self.assertEqual(cam.check_login("ffprobe", "192.168.1.13", "admin", "nope", 0, self.dir.name), "bad_login")


class TestConfig(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse("# c\nAPI_URL = http://x:8080/\nsetup_port=8090\n"),
                         {"API_URL": "http://x:8080/", "SETUP_PORT": "8090"})

    def test_mediamtx_config(self):
        source = cam.rtsp_url("192.168.1.13", "admin", "pw", 0)
        text = render_config(CAMERA_ID, source, 8888, "http://192.168.1.78:8080/v1/camera-device/jwks.json")
        self.assertIn("authMethod: jwt", text)
        self.assertIn('authJWTJWKS: "http://192.168.1.78:8080/v1/camera-device/jwks.json"', text)
        self.assertIn(f'  "{CAMERA_ID}":', text)
        self.assertIn("sourceOnDemand: true", text)
        for server in ("rtsp", "rtmp", "webrtc", "srt", "api", "playback"):
            self.assertIn(f"\n{server}: false", text)
        self.assertIn('hlsAddress: ":8888"', text)


class TestPusher(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.procs: list[FakeProc] = []
        self.commands = []

        def spawn(cmd, **_):
            self.commands.append(cmd)
            proc = FakeProc()
            self.procs.append(proc)
            return proc

        self.pusher = Pusher("ffmpeg", self.dir.name, clock=self.clock, spawn=spawn)

    def tearDown(self):
        self.dir.cleanup()

    def progress(self, us):
        with open(self.pusher.progress_path, "a") as f:
            f.write(f"frame=1\nout_time_us={us}\nprogress=continue\n")

    def test_command_copies_video_only(self):
        cmd = push_command("ffmpeg", ["-f", "concat", "-i", "/run/x/push.ffconcat"], "rtmps://live/key", "/run/p")
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertIn("-an", cmd)
        self.assertEqual(cmd[-1], "rtmps://live/key")

    def test_read_out_time(self):
        self.progress(1_000_000)
        self.progress(3_000_000)
        self.assertEqual(read_out_time_us(self.pusher.progress_path), 3_000_000)

    def test_same_session_starts_once(self):
        self.pusher.start("s1", "rtsp://cam", "rtmps://live/", "key")
        self.pusher.start("s1", "rtsp://cam", "rtmps://live/", "key")
        self.assertEqual(len(self.procs), 1)
        self.assertEqual(self.commands[0][-1], "rtmps://live/key")

    def test_progress_keeps_it_running(self):
        self.pusher.start("s1", "rtsp://cam", "rtmps://live/", "key")
        for i in range(10):
            self.clock.t += 2
            self.progress(i * 2_000_000)
            self.assertIsNone(self.pusher.check(lambda: None))
        self.assertEqual(len(self.procs), 1)

    def test_stall_restarts_with_the_new_address(self):
        self.pusher.start("s1", "rtsp://old", "rtmps://live/", "key")
        self.progress(1_000_000)
        self.clock.t += 1
        self.pusher.check(lambda: None)
        self.clock.t += STARTUP_GRACE + STALL_SECONDS
        reason = self.pusher.check(lambda: "rtsp://new")
        self.assertIn("no new video", reason)
        self.assertEqual(len(self.procs), 2)
        with open(self.commands[1][self.commands[1].index("-i") + 1]) as f:
            self.assertIn("file 'rtsp://new'", f.read())
        self.assertEqual(self.procs[0].signals, [signal.SIGTERM])

    def test_gives_up_after_max_restarts(self):
        self.pusher.start("s1", "rtsp://cam", "rtmps://live/", "key")
        for _ in range(MAX_RESTARTS):
            self.procs[-1].returncode = 1
            self.pusher.check(lambda: None)
        self.procs[-1].returncode = 1
        self.assertTrue(self.pusher.check(lambda: None).startswith("gave up"))
        self.assertTrue(self.pusher.gave_up)
        self.assertEqual(len(self.procs), MAX_RESTARTS + 1)

    def test_stop_kills_an_ffmpeg_that_ignores_sigterm(self):
        stubborn = FakeProc(ignore_term=True)
        self.pusher.spawn = lambda cmd, **_: stubborn
        self.pusher.start("s1", "rtsp://cam", "rtmps://live/", "key")
        self.pusher.stop("session over")
        self.assertEqual(stubborn.signals, [signal.SIGTERM])
        self.assertTrue(stubborn.killed)
        self.assertIsNone(self.pusher.session_id)


class BoxTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.dir.name, "credential"), os.path.join(self.dir.name, "camera.json"))
        self.store.save_pairing(Pairing("cam_key.secret", CAMERA_ID))
        self.store.save_camera(CameraSettings("192.168.1.13", "admin", "pw", "00:12:35:02:cc:61", 0))
        self.clock = Clock()
        self.started, self.stopped = [], []
        self.pusher = SimpleNamespace(
            streaming=False, session_id=None, restarts=0,
            start=lambda sid, src, url, key: (self.started.append((sid, src, url, key)), setattr(self.pusher, "session_id", sid)),
            stop=lambda reason: (self.stopped.append(reason), setattr(self.pusher, "session_id", None)),
            check=lambda relocate: None,
        )
        self.config = Config(api_url="http://api", state_dir=self.dir.name, runtime_dir=self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def box(self, api):
        box = Box(self.config, self.store, api, self.pusher, FakeHome(), clock=self.clock)
        box.camera_reachable = True
        box.lan_ip = "192.168.1.30"
        return box


class TestBox(BoxTestCase):
    SESSION = {"id": "s1", "expires_at": "x", "rtmps_url": "rtmps://live/", "stream_key": "k"}

    def test_open_session_starts_the_push(self):
        api = FakeApi([Response(200, {"session": self.SESSION, "poll_after_ms": 2000})])
        box = self.box(api)
        delay = box._exchange(self.store.pairing(), self.store.camera())
        self.assertEqual(delay, 2.0)
        sid, src, url, key = self.started[0]
        self.assertEqual((sid, url, key), ("s1", "rtmps://live/", "k"))
        self.assertTrue(src.startswith("rtsp://192.168.1.13:554/"))
        method, path, body, credential = api.calls[0]
        self.assertEqual(body["lan_url"], "http://192.168.1.30:8888")
        self.assertEqual(credential, "cam_key.secret")

    def test_session_over_stops_the_push_and_queues_a_snapshot(self):
        self.pusher.session_id = "s1"
        box = self.box(FakeApi([Response(200, {"session": None, "poll_after_ms": 5000})]))
        box._snapshot_due = False
        box._exchange(self.store.pairing(), self.store.camera())
        self.assertEqual(self.stopped, ["session over"])
        self.assertTrue(box._snapshot_due)

    def test_revoked_unpairs(self):
        box = self.box(FakeApi([Response(401, {"detail": {"code": "credential_revoked"}})]))
        box._exchange(self.store.pairing(), self.store.camera())
        self.assertIsNone(self.store.pairing())
        self.assertIn("credential refused", self.stopped)

    def test_other_401_keeps_the_credential(self):
        box = self.box(FakeApi([Response(401, {"detail": {"code": "unauthorized"}})]))
        box._exchange(self.store.pairing(), self.store.camera())
        self.assertIsNotNone(self.store.pairing())

    def test_dead_man_stops_the_push_when_koikeep_is_unreachable(self):
        api = FakeApi([Response(200, {"session": self.SESSION, "poll_after_ms": 2000})])
        box = self.box(api)
        box._exchange(self.store.pairing(), self.store.camera())
        api.responses = [ApiError("URLError")] * 3
        self.clock.t += DEAD_MAN_SECONDS - 5
        box._exchange(self.store.pairing(), self.store.camera())
        self.assertEqual(self.stopped, [])
        self.clock.t += 10
        box._exchange(self.store.pairing(), self.store.camera())
        self.assertEqual(self.stopped, ["KoiKeep unreachable"])

    def test_no_push_when_the_camera_is_unreachable(self):
        box = self.box(FakeApi([Response(200, {"session": self.SESSION, "poll_after_ms": 2000})]))
        box.camera_reachable = False
        box._exchange(self.store.pairing(), self.store.camera())
        self.assertEqual(self.started, [])

    def test_status_never_shows_the_password(self):
        box = self.box(FakeApi())
        self.assertNotIn("pw", json.dumps(box.status()["camera"]))


class TestSnapshotRequests(BoxTestCase):
    JPEG = b"\xff\xd8\xff\xe0" + b"0" * 2000

    def quiet_box(self, api):
        """A box that won't probe the network or take its hourly snapshot this turn."""
        box = self.box(api)
        box._camera_checked_at = self.clock.t
        box._snapshot_due, box._snapshot_at = False, self.clock.t
        return box

    def exchange_with(self, request_id):
        return Response(200, {"session": None, "snapshot_request": {"id": request_id, "expires_at": "x"},
                              "poll_after_ms": 2000})

    def test_request_is_answered_with_a_full_quality_grab(self):
        api = FakeApi([self.exchange_with("r1"), Response(200, {"request_id": "r1"})])
        box = self.quiet_box(api)
        with mock.patch("agent.box.grab", return_value=self.JPEG) as grab:
            self.assertEqual(box.turn(), 2.0)
        self.assertTrue(grab.call_args.kwargs["full"])
        self.assertTrue(grab.call_args.args[1].startswith("rtsp://192.168.1.13:554/"))
        self.assertEqual([c[1] for c in api.calls], ["/v1/camera-device/exchange", "/v1/camera-device/snapshots/r1"])
        self.assertEqual(api.calls[1][3], "cam_key.secret")

    def test_a_failed_grab_is_reported(self):
        api = FakeApi([self.exchange_with("r1"), Response(200, {"status": "failed"})])
        box = self.quiet_box(api)
        with mock.patch("agent.box.grab", return_value=None):
            box.turn()
        self.assertEqual(api.calls[1][1], "/v1/camera-device/snapshots/r1/failed")

    def test_an_unreachable_camera_reports_failure_without_grabbing(self):
        api = FakeApi([self.exchange_with("r1"), Response(200, {"status": "failed"})])
        box = self.quiet_box(api)
        box.camera_reachable = False
        with mock.patch("agent.box.grab") as grab:
            box.turn()
        grab.assert_not_called()
        self.assertEqual(api.calls[1][1], "/v1/camera-device/snapshots/r1/failed")

    def test_a_request_handed_over_twice_is_answered_once(self):
        api = FakeApi([self.exchange_with("r1"), Response(200, {}), self.exchange_with("r1")])
        box = self.quiet_box(api)
        with mock.patch("agent.box.grab", return_value=self.JPEG) as grab:
            box.turn()
            box.turn()
        self.assertEqual(grab.call_count, 1)
        self.assertEqual([c[1] for c in api.calls].count("/v1/camera-device/snapshots/r1"), 1)

    def test_a_request_is_answered_while_pushing(self):
        session = {"id": "s1", "expires_at": "x", "rtmps_url": "rtmps://live/", "stream_key": "k"}
        api = FakeApi([Response(200, {"session": session, "snapshot_request": {"id": "r2"}, "poll_after_ms": 2000}),
                       Response(200, {})])
        box = self.quiet_box(api)
        with mock.patch("agent.box.grab", return_value=self.JPEG):
            box.turn()
        self.assertEqual(self.pusher.session_id, "s1")
        self.assertIn("/v1/camera-device/snapshots/r2", [c[1] for c in api.calls])

    def test_an_upload_error_doesnt_stop_the_loop(self):
        api = FakeApi([self.exchange_with("r1"), ApiError("URLError")])
        box = self.quiet_box(api)
        with mock.patch("agent.box.grab", return_value=self.JPEG):
            self.assertEqual(box.turn(), 2.0)
        self.assertIsNone(box._shot_id)

    def test_no_request_no_grab(self):
        box = self.quiet_box(FakeApi([Response(200, {"session": None, "poll_after_ms": 5000})]))
        with mock.patch("agent.box.grab") as grab:
            box.turn()
        grab.assert_not_called()


class TestPairing(unittest.TestCase):
    def test_pairs_and_saves_the_credential(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(os.path.join(d, "credential"), os.path.join(d, "camera.json"))
            api = FakeApi([
                Response(201, {"pairing_id": "p1", "claim_code": "K7QM-4XPA", "expires_at": "later"}),
                Response(202, {"status": "pending"}),
                Response(200, {"status": "completed", "camera_id": CAMERA_ID, "credential": "cam_k.s"}),
            ])
            paired = []
            pairer = Pairer(api, store, paired.append, sleep=lambda s: None)
            status = pairer.start()
            self.assertEqual((status["state"], status["claim_code"]), ("waiting", "K7QM-4XPA"))
            proof_hash = api.calls[0][2]["proof_sha256"]
            self.assertEqual(len(proof_hash), 64)
            for _ in range(100):
                if paired:
                    break
                time.sleep(0.01)
            self.assertEqual(store.pairing(), Pairing("cam_k.s", CAMERA_ID))
            self.assertEqual(pairer.state, "paired")
            self.assertNotIn(api.calls[1][2]["proof"], proof_hash)

    def test_already_paired(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(os.path.join(d, "credential"), os.path.join(d, "camera.json"))
            store.save_pairing(Pairing("cam_k.s", CAMERA_ID))
            api = FakeApi()
            self.assertEqual(Pairer(api, store, lambda p: None).start(), {"state": "paired"})
            self.assertEqual(api.calls, [])


class TestStore(unittest.TestCase):
    def test_files_are_private(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(os.path.join(d, "credential"), os.path.join(d, "camera.json"))
            store.save_camera(CameraSettings("192.168.1.13", "admin", "pw"))
            store.save_pairing(Pairing("cam_k.s", CAMERA_ID))
            for path in (store.camera_path, store.credential_path):
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            store.forget_pairing()
            self.assertIsNone(store.pairing())


class TestSetupPage(BoxTestCase):
    def setUp(self):
        super().setUp()
        self.config = Config(api_url="http://api", state_dir=self.dir.name, runtime_dir=self.dir.name, setup_port=0)
        self.server = serve(self.box(FakeApi()), self.config)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def test_page_shows_the_camera_but_not_its_password(self):
        with urllib.request.urlopen(self.base + "/") as resp:
            page = resp.read().decode()
        self.assertIn("192.168.1.13", page)
        self.assertNotIn("value='pw'", page)
        self.assertEqual(resp.headers["Cache-Control"], "no-store")

    def test_forms_need_the_page_token(self):
        req = urllib.request.Request(self.base + "/pair", data=b"t=wrong", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req)
        self.assertEqual(caught.exception.code, 400)

    def test_local_status_api(self):
        with urllib.request.urlopen(self.base + "/api/status") as resp:
            status = json.load(resp)
        self.assertTrue(status["paired"])
        self.assertNotIn("password", status["camera"])


if __name__ == "__main__":
    unittest.main()


class TestHealth(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.dir.cleanup()

    def file(self, name, text):
        path = os.path.join(self.dir.name, name)
        with open(path, "w", encoding="ascii") as f:
            f.write(text)
        return path

    def test_reads_the_pi_files(self):
        self.assertEqual(health.uptime_s(self.file("uptime", "612.47 2301.10\n")), 612)
        meminfo = "MemTotal:  425000 kB\nMemFree:  100000 kB\nMemAvailable:  221184 kB\n"
        self.assertEqual(health.mem_available_mb(self.file("meminfo", meminfo)), 216)
        self.assertEqual(health.cpu_temp_c(self.file("temp", "43470\n")), 43.5)
        wireless = ("Inter-| sta-|   Quality        |   Discarded packets\n"
                    " face | tus | link level noise |  nwid  crypt\n"
                    " wlan0: 0000   66.  -44.  -256        0      0      0   1093      0        0\n")
        self.assertEqual(health.wifi_signal_dbm(self.file("wireless", wireless)), -44)

    def test_throttle_flags(self):
        self.assertEqual(health.throttle_flags(lambda: "throttled=0x0\n"), [])
        self.assertEqual(health.throttle_flags(lambda: "throttled=0x50005\n"),
                         ["undervoltage", "throttled", "undervoltage_since_boot", "throttled_since_boot"])
        # What the Pi 3B bench reported on 2026-12-05.
        self.assertEqual(health.throttle_flags(lambda: "throttled=0x50000\n"),
                         ["undervoltage_since_boot", "throttled_since_boot"])

    def test_missing_files_give_none(self):
        missing = os.path.join(self.dir.name, "nope")
        self.assertIsNone(health.uptime_s(missing))
        self.assertIsNone(health.mem_available_mb(missing))
        self.assertIsNone(health.cpu_temp_c(missing))
        self.assertIsNone(health.wifi_signal_dbm(missing))
        self.assertIsNone(health.throttle_flags(lambda: None))
        self.assertIsNone(health.throttle_flags(lambda: "VCHI initialization failed\n"))
        self.assertIsNone(health.wifi_signal_dbm(self.file("nowifi", "Inter-| sta-|\n face | tus |\n")))

    def test_snapshot_is_small_enough_for_the_check_in(self):
        self.assertLess(len(json.dumps(health.snapshot())), 400)


class TestSdNotify(unittest.TestCase):
    def test_without_systemd_it_does_nothing(self):
        self.assertFalse(notify("WATCHDOG=1", env={}))

    def test_sends_to_the_notify_socket(self):
        directory = tempfile.mkdtemp(dir="/tmp")  # short: socket paths are limited to ~100 bytes
        path = os.path.join(directory, "n")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            server.bind(path)
            self.assertTrue(notify("WATCHDOG=1", env={"NOTIFY_SOCKET": path}))
            self.assertEqual(server.recv(64), b"WATCHDOG=1")
        finally:
            server.close()
            os.unlink(path)
            os.rmdir(directory)

    def test_a_dead_socket_is_not_an_error(self):
        self.assertFalse(notify("WATCHDOG=1", env={"NOTIFY_SOCKET": "/tmp/koikeep-no-such-socket"}))


class TestWatchdogAndHealth(BoxTestCase):
    def test_every_turn_reports_to_the_watchdog_even_after_an_error(self):
        beats = []
        box = Box(self.config, self.store, FakeApi(), self.pusher, FakeHome(), clock=self.clock,
                  heartbeat=lambda: beats.append(1))
        turns = []

        def turn():
            turns.append(1)
            if len(turns) == 1:
                raise RuntimeError("boom")
            box._stopping.set()
            return 0.0

        box.turn = turn
        box._wake.wait = lambda delay: None
        box.run()
        self.assertEqual((len(turns), len(beats)), (2, 2))

    def test_check_in_and_status_carry_health(self):
        api = FakeApi([Response(200, {"session": None, "poll_after_ms": 5000})])
        box = self.box(api)
        box._exchange(self.store.pairing(), self.store.camera())
        diagnostics = api.calls[0][2]["diagnostics"]
        for key in ("uptime_s", "mem_available_mb", "cpu_temp_c", "wifi_signal_dbm", "throttle_flags"):
            self.assertIn(key, diagnostics)
        self.assertIn("health", box.status())


WIFI_KEYFILE = b"[connection]\nid=netplan-wlan0-Home\nuuid=7db94db4-e2ee-3b7d-96f5-a7388009bde4\ntype=wifi\n[wifi]\nssid=Home\n"
NETPLAN_YAML = b"network:\n  version: 2\n  wifis:\n    wlan0: {}\n"


class TestNetGuard(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = self.dir.name
        self.keyfiles, self.netplan = os.path.join(root, "nm"), os.path.join(root, "netplan")
        self.generated, self.backup = os.path.join(root, "run"), os.path.join(root, "backup")
        for d in (self.keyfiles, self.netplan, self.generated):
            os.makedirs(d)
        self.hosts = os.path.join(root, "hosts")
        self.watched = [(self.keyfiles, b"[connection]"), (self.netplan, b"network:"), (self.hosts, b"localhost")]
        self.logs = []

    def tearDown(self):
        self.dir.cleanup()

    def put(self, path, data):
        with open(path, "wb") as f:
            f.write(data)

    def get(self, path):
        with open(path, "rb") as f:
            return f.read()

    def check(self):
        return netguard.check(self.watched, self.backup, self.logs.append)

    def test_healthy(self):
        self.assertTrue(netguard.healthy(NETPLAN_YAML, b"network:"))
        self.assertFalse(netguard.healthy(b"", b"network:"))
        self.assertFalse(netguard.healthy(b"\0" * 539, b"network:"))
        self.assertFalse(netguard.healthy(NETPLAN_YAML[:10] + b"\0" * 20, b"network:"))
        self.assertFalse(netguard.healthy(b"[wifi]\nssid=x\n", b"[connection]"))

    def test_the_z6_cut_4_damage_is_repaired(self):
        """One profile emptied, one zero-filled (what cut 4 did): both come back."""
        a, b = os.path.join(self.netplan, "90-NM-75a1.yaml"), os.path.join(self.netplan, "90-NM-7db9.yaml")
        self.put(a, NETPLAN_YAML); self.put(b, NETPLAN_YAML.replace(b"wlan0", b"wlan1"))
        self.put(self.hosts, b"127.0.0.1 localhost\n")
        self.assertEqual(len(self.check()["saved"]), 3)
        self.put(a, b""); self.put(b, b"\0" * 539)
        report = self.check()
        self.assertEqual(sorted(report["restored"]), sorted([a, b]))
        self.assertEqual(self.get(a), NETPLAN_YAML)
        self.assertEqual(self.get(b), NETPLAN_YAML.replace(b"wlan0", b"wlan1"))
        self.assertEqual(len(self.logs), 2)

    def test_restored_file_keeps_its_permissions(self):
        path = os.path.join(self.keyfiles, "Home.nmconnection")
        self.put(path, WIFI_KEYFILE); os.chmod(path, 0o600)
        self.check()
        self.put(path, b"")
        self.check()
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(self.get(path), WIFI_KEYFILE)

    def test_damaged_with_no_copy_is_set_aside(self):
        path = os.path.join(self.netplan, "90-NM-new.yaml")
        self.put(path, b"\0" * 100)
        report = self.check()
        self.assertEqual(report["set_aside"], [path])
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(os.path.join(self.backup, "set-aside", "90-NM-new.yaml")))

    def test_a_damaged_single_file_without_a_copy_stays_put(self):
        self.put(self.hosts, b"")
        self.check()
        self.assertTrue(os.path.exists(self.hosts))

    def test_changes_update_the_copy_and_removals_forget_it(self):
        path = os.path.join(self.keyfiles, "Home.nmconnection")
        self.put(path, WIFI_KEYFILE)
        self.check()
        self.put(path, WIFI_KEYFILE + b"[ipv4]\nmethod=auto\n")
        self.assertEqual(self.check()["saved"], [path])
        os.unlink(path)
        self.assertEqual(self.check()["forgotten"], ["Home.nmconnection"])
        self.put(path, b"")  # a new, broken file of the same name: no stale copy to restore
        self.assertEqual(self.check()["restored"], [])

    def migrate(self, ran):
        return netguard.migrate(self.netplan, self.generated, self.keyfiles, self.backup,
                                run=ran.append, log=self.logs.append)

    def test_migrate_moves_netplan_profiles_into_networkmanager(self):
        yaml = os.path.join(self.netplan, "90-NM-7db94db4.yaml")
        self.put(yaml, NETPLAN_YAML)
        self.put(os.path.join(self.generated, "netplan-wlan0-Home.nmconnection"), WIFI_KEYFILE)
        ran = []
        moved = self.migrate(ran)
        dest = os.path.join(self.keyfiles, "koikeep-7db94db4-e2ee-3b7d-96f5-a7388009bde4.nmconnection")
        self.assertEqual(moved, [dest])
        self.assertEqual(self.get(dest), WIFI_KEYFILE)
        self.assertEqual(os.stat(dest).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(yaml))
        self.assertTrue(os.path.exists(os.path.join(self.backup, "netplan-moved", "90-NM-7db94db4.yaml")))
        self.assertEqual(ran, [["netplan", "generate"], ["nmcli", "connection", "reload"]])

    def test_migrate_does_nothing_without_netplan_files(self):
        ran = []
        self.assertEqual(self.migrate(ran), [])
        self.assertEqual(ran, [])

    def test_migrate_leaves_damaged_netplan_alone(self):
        self.put(os.path.join(self.netplan, "90-NM-a.yaml"), b"")
        self.put(os.path.join(self.generated, "netplan-wlan0-Home.nmconnection"), WIFI_KEYFILE)
        ran = []
        self.assertEqual(self.migrate(ran), [])
        self.assertEqual(ran, [])
        self.assertTrue(os.path.exists(os.path.join(self.netplan, "90-NM-a.yaml")))

