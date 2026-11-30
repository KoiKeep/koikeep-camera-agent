#!/bin/sh
# Install or update the camera agent. Run from the copied repo folder:
#   sudo ./install.sh --bench --api http://192.168.1.78:8080
#
# --bench  installs only the agent, its user, MediaMTX and the service. It
#          changes nothing system-wide (no read-only root, watchdog or
#          hostname), so it can sit beside other services such as the feeder
#          agent on the Pi 3B. The full box setup comes in C0.2.
# --api    the KoiKeep API address, written to /etc/koikeep-camera/agent.conf
#          the first time (an existing agent.conf is left alone).
set -eu
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"

MODE=""
API_URL=""
while [ $# -gt 0 ]; do
    case "$1" in
        --bench) MODE=bench ;;
        --api) shift; API_URL="${1:-}" ;;
        *) echo "unknown option $1" >&2; exit 1 ;;
    esac
    shift
done
[ "$MODE" = bench ] || { echo "only --bench is available in C0.1" >&2; exit 1; }

MEDIAMTX_VERSION=v1.21.4
MEDIAMTX_SHA256=47784081da54c0608ea4dc359f5cfb19880209434769c532b3ed3a67ea99c29d  # linux_arm64, from the release's checksums.sha256
[ "$(uname -m)" = aarch64 ] || { echo "this build expects a 64-bit Raspberry Pi OS (aarch64)" >&2; exit 1; }

command -v ffmpeg >/dev/null 2>&1 || apt-get install -y ffmpeg

id koikeep-camera >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin koikeep-camera

install -d -m 755 /opt/koikeep-camera
rm -rf /opt/koikeep-camera/agent /opt/koikeep-camera/bin
cp -R "$HERE/agent" "$HERE/bin" /opt/koikeep-camera/
find /opt/koikeep-camera -name __pycache__ -prune -exec rm -rf {} +
chmod 755 /opt/koikeep-camera/bin/koikeep-camera
ln -sf /opt/koikeep-camera/bin/koikeep-camera /usr/local/bin/koikeep-camera

if [ "$(/opt/koikeep-camera/mediamtx/mediamtx --version 2>/dev/null || true)" != "$MEDIAMTX_VERSION" ]; then
    TMP="$(mktemp -d)"
    curl -fsSL -o "$TMP/m.tgz" \
        "https://github.com/bluenviron/mediamtx/releases/download/$MEDIAMTX_VERSION/mediamtx_${MEDIAMTX_VERSION}_linux_arm64.tar.gz"
    echo "$MEDIAMTX_SHA256  $TMP/m.tgz" | sha256sum -c - >/dev/null || { echo "MediaMTX checksum mismatch" >&2; rm -rf "$TMP"; exit 1; }
    install -d -m 755 /opt/koikeep-camera/mediamtx
    tar -xzf "$TMP/m.tgz" -C "$TMP" mediamtx
    install -m 755 "$TMP/mediamtx" /opt/koikeep-camera/mediamtx/mediamtx
    rm -rf "$TMP"
    echo "Installed MediaMTX $MEDIAMTX_VERSION"
fi
chown -R root:root /opt/koikeep-camera

install -d -m 755 /etc/koikeep-camera
if [ ! -f /etc/koikeep-camera/agent.conf ]; then
    [ -n "$API_URL" ] || { echo "first install needs --api <KoiKeep API URL>" >&2; exit 1; }
    printf 'API_URL=%s\nSETUP_PORT=8090\nHLS_PORT=8888\n' "$API_URL" > /etc/koikeep-camera/agent.conf
    chmod 644 /etc/koikeep-camera/agent.conf
fi

install -m 644 "$HERE/systemd/koikeep-camera.service" /etc/systemd/system/koikeep-camera.service
systemctl daemon-reload
systemctl enable koikeep-camera >/dev/null
systemctl restart koikeep-camera
sleep 2
systemctl --no-pager --lines=5 status koikeep-camera || true
echo "Setup page: http://$(hostname -I | awk '{print $1}'):$(grep -E '^SETUP_PORT=' /etc/koikeep-camera/agent.conf | cut -d= -f2)/"
