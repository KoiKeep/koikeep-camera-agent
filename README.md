# koikeep-camera-agent

The KoiKeep camera box: a small Linux computer on the home network that lets
KoiKeep show a pond camera (bench camera: Barlus UW-S5-3PBX10, an
H.264 RTSP camera on a Xiongmai board).

- **At home**, MediaMTX serves the camera as low-latency HLS on the LAN. Each
  request needs a 10-minute token from the KoiKeep API, which MediaMTX checks
  against `/v1/camera-device/jwks.json`. The camera is read only while
  someone watches.
- **Away**, when KoiKeep opens a remote session, FFmpeg copies the camera's
  H.264 to a Cloudflare Stream live input over RTMPS. The push stops when the
  session ends (5 minutes; 60 minutes a day), and it also stops on its own if
  KoiKeep can't be reached for 30 s. A stalled push is restarted, following
  the camera if its address changed.
- **Snapshots** (640 px JPEG) go to KoiKeep hourly and after each remote
  session, for the app's Home tile.
- **Setup page** at `http://<box>:8090/`: finds the camera, checks its
  login, and shows the pairing code to type into KoiKeep. The camera
  password stays on the box (`/var/lib/koikeep-camera/camera.json`, 0600).

Plan and results: `koikeep-hardware/docs/C0.1 Plan - Camera box bench.md`.

## Install (C0.1 bench mode)

Copy the folder to the box, then:

```sh
sudo ./install.sh --bench --api http://192.168.1.78:8080
```

`--bench` installs the agent in `/opt/koikeep-camera`, its `koikeep-camera`
user, MediaMTX v1.21.4 (checksum-verified) and the systemd service. It
changes nothing else on the system, so it can run beside the feeder agent on
the Pi 3B. The full box setup (read-only root, watchdog, port 80) is C0.2 on
the Pi Zero 2 W.

```sh
koikeep-camera status    # health, as JSON
koikeep-camera pair      # prints a pairing code
koikeep-camera unpair    # erases the credential
journalctl -u koikeep-camera -f
```

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

Standard library only, so the tests run on the box as well as on a Mac.
