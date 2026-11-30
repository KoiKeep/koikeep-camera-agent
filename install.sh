#!/bin/sh
# Install or update the KoiKeep camera box agent on a Raspberry Pi
# (Raspberry Pi OS Lite, 64-bit). On the Pi, one line does it:
#
#   curl -fsSL https://raw.githubusercontent.com/KoiKeep/koikeep-camera-agent/v0.2.0/install.sh | sudo sh
#
# Run that way, it downloads this same tagged version of the agent from
# GitHub. It can also be run from a copy of the repo: sudo ./install.sh
#
# --api URL  the KoiKeep API (default: KoiKeep's production API). Changing it
#            on an installed box forgets the box's pairing, since a pairing
#            belongs to one API; pair it again from its setup page.
# --bench    accepted for C0.1 scripts. Until C0.2 every install is a bench
#            install: only the agent, its user, MediaMTX and the service. It
#            changes nothing system-wide (no read-only root, watchdog or
#            hostname), so it can sit beside other services.
set -eu
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }

VERSION=v0.2.0
REPO=KoiKeep/koikeep-camera-agent
DEFAULT_API_URL=https://koikeep-api-service-655218517654.us-east1.run.app

API_URL=""
while [ $# -gt 0 ]; do
    case "$1" in
        --bench) ;;
        --api) shift; API_URL="${1:-}"; [ -n "$API_URL" ] || { echo "--api needs a URL" >&2; exit 1; } ;;
        *) echo "unknown option $1" >&2; exit 1 ;;
    esac
    shift
done

[ "$(uname -m)" = aarch64 ] || { echo "this needs 64-bit Raspberry Pi OS (aarch64)" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "python3 is missing (Raspberry Pi OS Lite includes it)" >&2; exit 1; }

# Piped from curl there is no repo folder next to this script: fetch the
# tagged release and run from it.
HERE="$(cd "$(dirname "$0")" 2>/dev/null && pwd || true)"
if [ -z "$HERE" ] || [ ! -d "$HERE/agent" ] || [ ! -f "$HERE/systemd/koikeep-camera.service" ]; then
    SRC="$(mktemp -d)"
    trap 'rm -rf "$SRC"' EXIT
    echo "Downloading the camera box agent $VERSION…"
    curl -fsSL "https://github.com/$REPO/archive/refs/tags/$VERSION.tar.gz" | tar -xz -C "$SRC" --strip-components=1
    HERE="$SRC"
fi

MEDIAMTX_VERSION=v1.21.4
MEDIAMTX_SHA256=47784081da54c0608ea4dc359f5cfb19880209434769c532b3ed3a67ea99c29d  # linux_arm64, from the release's checksums.sha256

command -v ffmpeg >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq ffmpeg; }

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

CONF=/etc/koikeep-camera/agent.conf
install -d -m 755 /etc/koikeep-camera
if [ ! -f "$CONF" ]; then
    printf 'API_URL=%s\nSETUP_PORT=8090\nHLS_PORT=8888\n' "${API_URL:-$DEFAULT_API_URL}" > "$CONF"
    chmod 644 "$CONF"
elif [ -n "$API_URL" ] && [ "$(grep -E '^API_URL=' "$CONF" | cut -d= -f2-)" != "$API_URL" ]; then
    # A new API: the old pairing means nothing there. The camera's address
    # and password (camera.json) are kept.
    systemctl stop koikeep-camera 2>/dev/null || true
    sed -i "s|^API_URL=.*|API_URL=$API_URL|" "$CONF"
    rm -f /var/lib/koikeep-camera/credential
    echo "API changed to $API_URL: pair the box again from its setup page."
fi

install -m 644 "$HERE/systemd/koikeep-camera.service" /etc/systemd/system/koikeep-camera.service
systemctl daemon-reload
systemctl enable koikeep-camera >/dev/null
systemctl restart koikeep-camera
sleep 2
systemctl --no-pager --lines=5 status koikeep-camera || true
echo
echo "Camera box agent $VERSION is running."
echo "Open its setup page from a phone or computer on the same Wi-Fi:"
echo "  http://$(hostname -I | awk '{print $1}'):$(grep -E '^SETUP_PORT=' "$CONF" | cut -d= -f2)/"
