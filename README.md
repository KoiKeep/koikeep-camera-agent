# KoiKeep camera box

The software for a KoiKeep camera box: a Raspberry Pi on your home network
that lets the [KoiKeep](https://mykoikeep.com) app show your underwater pond
camera. It works with H.264 RTSP cameras. It was built and tested with a
Barlus UW-S5-3PBX10, which runs on a Xiongmai board. The step-by-step build
guide is at **https://mykoikeep.com/camera-box/**.

## Install

Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager, entering your
Wi-Fi and a user in its settings. Then, on the Pi:

```sh
curl -fsSL https://raw.githubusercontent.com/KoiKeep/koikeep-camera-agent/v0.2.0/install.sh | sudo sh
```

The script installs the agent in `/opt/koikeep-camera`, a `koikeep-camera`
system user, MediaMTX v1.21.4 (checksum-verified) and FFmpeg, and starts the
`koikeep-camera` service. It prints the box's setup page address,
`http://<box>:8090/`. Open that page from a phone or computer on the same
Wi-Fi. It finds the camera, checks the camera's login and gives you a pairing
code to type into KoiKeep (My Pond → Camera).

Run the same line again to update.

## What it does

- **At home**, MediaMTX serves the camera as low-latency HLS on your network.
  Each viewer needs a 10-minute token from KoiKeep, and MediaMTX checks it
  against KoiKeep's public key. The video doesn't leave your network.
- **Away from home**, while you watch in the app, FFmpeg copies the camera's
  video (no audio) to Cloudflare Stream over an encrypted connection. The push
  stops when the session ends (5 minutes at a time, up to 60 minutes a day).
  It also stops on its own if KoiKeep can't be reached for 30 seconds.
  KoiKeep deletes the recordings within about 15 minutes of the session ending.
- **A snapshot** (a 640 px JPEG) goes to KoiKeep once an hour and after each
  remote session, for the app's Home tile. Only the latest is kept.
- **The camera's password stays on the box**
  (`/var/lib/koikeep-camera/camera.json`, readable only by the agent). It
  never goes to KoiKeep.

The box checks in with KoiKeep every few seconds. Each check-in reports
whether the camera answers and the box's local address, so the app can find
it at home.

## Commands

```sh
koikeep-camera status    # health, as JSON
koikeep-camera pair      # prints a pairing code
koikeep-camera unpair    # erases the box's pairing
journalctl -u koikeep-camera -f
```

## Removing it

1. Remove the camera in KoiKeep (My Pond → Camera → Remove). This deletes its
   snapshot and its Cloudflare Stream input.
2. On the Pi, stop and delete the agent:

```sh
sudo systemctl disable --now koikeep-camera
sudo rm -rf /opt/koikeep-camera /etc/koikeep-camera /var/lib/koikeep-camera \
  /etc/systemd/system/koikeep-camera.service /usr/local/bin/koikeep-camera
sudo userdel koikeep-camera
```

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

Standard library only, so the tests run on the box as well as on a Mac.

## License

MIT. See [LICENSE](LICENSE).
