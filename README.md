# KoiKeep camera box

The software for a KoiKeep camera box: a Raspberry Pi on your home network
that lets the [KoiKeep](https://mykoikeep.com) app show your underwater pond
camera. It works with H.264 RTSP cameras. It was built and tested with a
Barlus UW-S5-3PBX10, which runs on a Xiongmai board. The step-by-step build
guide is at **https://mykoikeep.com/camera-box/**.

## Install

Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager. In its
settings, name the Pi `koikeep-camera` and enter your Wi-Fi, a user, and SSH.
Then, on the Pi:

```sh
curl -fsSL https://raw.githubusercontent.com/KoiKeep/koikeep-camera-agent/v0.4.0/install.sh | sudo sh
```

The script installs the agent in `/opt/koikeep-camera`, a `koikeep-camera`
system user, MediaMTX v1.21.4 (checksum-verified) and FFmpeg, and starts the
`koikeep-camera` service. It prints the box's setup page address,
`http://koikeep-camera.local/` (or its IP address). Open that page from a phone
or computer on the same Wi-Fi. It finds the camera, checks the camera's login
and gives you a pairing code to type into KoiKeep (My Pond → Camera).

Because the box is meant to run unattended for months, the script also sets
up the Pi for that. Each change is one small file:

| What | File |
|---|---|
| Wi-Fi power saving off (it drops connections and stalls video) | `/etc/NetworkManager/conf.d/99-koikeep-wifi-powersave-off.conf` |
| SSH doesn't mark its traffic for priority (some routers drop it, and sessions hang after sign-in) | `/etc/ssh/sshd_config.d/10-koikeep-ipqos.conf` |
| The hardware watchdog: a hung Pi reboots within about 15 s | `/etc/systemd/system.conf.d/koikeep-watchdog.conf` |
| The system log kept across power cuts, capped at 50 MB | `/etc/systemd/journald.conf.d/koikeep-camera.conf` |
| Debian security updates install on their own (only those); a reboot, if one is needed, at 04:00 | `/etc/apt/apt.conf.d/52koikeep-camera` |
| Network settings survive power cuts: the Wi-Fi profile moves out of netplan (which NetworkManager rewrites at every boot) into NetworkManager's own folder, and a check before networking starts puts back any damaged network file from a saved copy | `/etc/NetworkManager/system-connections/koikeep-<id>.nmconnection`, `/etc/systemd/system/koikeep-network-guard.service`, copies in `/var/lib/koikeep-network-guard` (the old netplan files are kept there too) |
| cloud-init turned off once Imager's first-boot setup is done (it rewrites `/etc/hosts` at every boot) | `/etc/cloud/cloud-init.disabled` |

The agent itself is watched too: if it stops answering for 2 minutes, systemd
restarts it.

To install on a Pi that also does other things, add `--bench`
(`… | sudo sh -s -- --bench`): only the agent and its service are installed,
the setup page stays on port 8090, the agent's CPU is capped at 60%, and
nothing system-wide changes.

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
koikeep-camera status    # pairing, camera and the box's health (memory, temperature, Wi-Fi, undervoltage), as JSON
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
  /etc/systemd/system/koikeep-camera.service /etc/systemd/system/koikeep-camera.service.d \
  /usr/local/bin/koikeep-camera
sudo userdel koikeep-camera
```

3. If you'll keep using the Pi for something else, you can also remove the
   system settings from the table above (or keep them; they do no harm):

```sh
sudo systemctl disable koikeep-network-guard
sudo rm -f /etc/NetworkManager/conf.d/99-koikeep-wifi-powersave-off.conf \
  /etc/systemd/system/koikeep-network-guard.service /etc/cloud/cloud-init.disabled \
  /etc/ssh/sshd_config.d/10-koikeep-ipqos.conf \
  /etc/systemd/system.conf.d/koikeep-watchdog.conf \
  /etc/systemd/journald.conf.d/koikeep-camera.conf \
  /etc/apt/apt.conf.d/52koikeep-camera
sudo reboot
```

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

Standard library only, so the tests run on the box as well as on a Mac.

## License

MIT. See [LICENSE](LICENSE).
