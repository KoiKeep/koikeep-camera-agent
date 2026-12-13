#!/bin/sh
# Install or update the KoiKeep camera box agent on a Raspberry Pi
# (Raspberry Pi OS Lite, 64-bit). On the Pi, one line does it:
#
#   curl -fsSL https://raw.githubusercontent.com/KoiKeep/koikeep-camera-agent/v0.4.1/install.sh | sudo sh
#
# Run that way, it downloads this same tagged version of the agent from
# GitHub. It can also be run from a copy of the repo: sudo ./install.sh
#
# --api URL  the KoiKeep API (default: KoiKeep's production API). Changing it
#            on an installed box forgets the box's pairing, since a pairing
#            belongs to one API; pair it again from its setup page.
# --bench    for a Pi that also runs other things: installs only the agent,
#            its user, MediaMTX and the service (setup page on port 8090,
#            CPU capped at 60%), and changes nothing system-wide.
#
# Without --bench (a dedicated camera box) it also sets up the Pi for
# running unattended:
#   - Wi-Fi power saving off (it drops connections and stalls video);
#   - SSH stops marking its traffic for priority (IPQoS none), which makes
#     sessions hang after sign-in on some routers;
#   - the hardware watchdog: a hung Pi reboots itself within about 15 s;
#   - the system log kept across power cuts, capped at 50 MB;
#   - Debian security updates installed automatically (only those);
#   - network settings that survive power cuts: the Wi-Fi profile moved out
#     of netplan into NetworkManager's own folder, and a check at every boot
#     that puts back a damaged network file (koikeep-network-guard);
#   - cloud-init turned off once Imager's first-boot setup is done;
#   - the setup page on port 80: http://<the Pi's name>.local/
# Each of these is its own small file, named after KoiKeep, listed by
# the README's "Removing it".
set -eu
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }

VERSION=v0.4.1
REPO=KoiKeep/koikeep-camera-agent
DEFAULT_API_URL=https://koikeep-api-service-655218517654.us-east1.run.app

API_URL=""
BENCH=0
while [ $# -gt 0 ]; do
    case "$1" in
        --bench) BENCH=1 ;;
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

APT_UPDATED=0
apt_install() {
    [ "$APT_UPDATED" = 1 ] || { apt-get update -qq; APT_UPDATED=1; }
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@"
}

command -v ffmpeg >/dev/null 2>&1 || apt_install ffmpeg

id koikeep-camera >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin koikeep-camera

# Stop a running agent first: an update replaces its files, and the port
# check below must not find the agent's own setup page.
systemctl stop koikeep-camera 2>/dev/null || true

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

# -- settings ------------------------------------------------------------------

CONF=/etc/koikeep-camera/agent.conf
conf_get() { grep -E "^$1=" "$CONF" 2>/dev/null | cut -d= -f2- || true; }
conf_set() {
    if grep -qE "^$1=" "$CONF"; then sed -i "s|^$1=.*|$1=$2|" "$CONF"; else echo "$1=$2" >> "$CONF"; fi
}
port_busy() { ss -Hltn "sport = :$1" 2>/dev/null | grep -q .; }

install -d -m 755 /etc/koikeep-camera
if [ ! -f "$CONF" ]; then
    printf 'API_URL=%s\nSETUP_PORT=8090\nHLS_PORT=8888\n' "${API_URL:-$DEFAULT_API_URL}" > "$CONF"
    chmod 644 "$CONF"
elif [ -n "$API_URL" ] && [ "$(conf_get API_URL)" != "$API_URL" ]; then
    # A new API: the old pairing means nothing there. The camera's address
    # and password (camera.json) are kept.
    conf_set API_URL "$API_URL"
    rm -f /var/lib/koikeep-camera/credential
    echo "API changed to $API_URL: pair the box again from its setup page."
fi

# -- system setup (not in --bench) ------------------------------------------------

DROPIN=/etc/systemd/system/koikeep-camera.service.d
if [ "$BENCH" = 1 ]; then
    install -d -m 755 "$DROPIN"
    printf '[Service]\n# Bench install: share the Pi politely with other services.\nNice=10\nCPUQuota=60%%\n' > "$DROPIN/bench.conf"
else
    rm -f "$DROPIN/bench.conf"
    rmdir "$DROPIN" 2>/dev/null || true

    # Setup page on port 80, unless something else already uses it.
    if [ "$(conf_get SETUP_PORT)" != 80 ]; then
        if port_busy 80; then
            echo "Port 80 is in use by another program; the setup page stays on port $(conf_get SETUP_PORT)."
        else
            conf_set SETUP_PORT 80
        fi
    fi

    # Wi-Fi power saving off: now, and from every boot on.
    if [ -d /etc/NetworkManager/conf.d ]; then
        printf '# KoiKeep camera box: power saving drops connections and stalls video.\n[connection]\nwifi.powersave = 2\n' \
            > /etc/NetworkManager/conf.d/99-koikeep-wifi-powersave-off.conf
    fi
    for IFACE in $(ls /sys/class/net 2>/dev/null); do
        [ -d "/sys/class/net/$IFACE/wireless" ] && iw dev "$IFACE" set power_save off 2>/dev/null || true
    done

    # SSH: no priority marking, which some routers drop (sessions hang after
    # sign-in). Only when SSH is installed; nothing else about SSH changes.
    if [ -d /etc/ssh/sshd_config.d ]; then
        printf '# KoiKeep camera box: some routers drop priority-marked traffic.\nIPQoS none\n' \
            > /etc/ssh/sshd_config.d/10-koikeep-ipqos.conf
        systemctl reload ssh 2>/dev/null || true
    fi

    # Hardware watchdog: systemd feeds it; if the system hangs, the board resets.
    install -d -m 755 /etc/systemd/system.conf.d
    printf '# KoiKeep camera box: reboot a hung system.\n[Manager]\nRuntimeWatchdogSec=15s\nRebootWatchdogSec=2min\n' \
        > /etc/systemd/system.conf.d/koikeep-watchdog.conf
    systemctl daemon-reexec

    # The log survives power cuts, within 50 MB. Raspberry Pi OS keeps it in
    # memory only (/usr/lib/systemd/journald.conf.d/40-rpi-volatile-storage.conf);
    # this file sorts after that one, so it wins. After the restart, journald
    # still writes to memory until it's told to flush to disk (normally only
    # at boot): without the flush, a crash before the next reboot loses
    # everything since the install (found in test Z-7, 2026-12-05).
    install -d -m 755 /etc/systemd/journald.conf.d
    printf '# KoiKeep camera box\n[Journal]\nStorage=persistent\nSystemMaxUse=50M\n' \
        > /etc/systemd/journald.conf.d/koikeep-camera.conf
    systemctl restart systemd-journald
    journalctl --flush 2>/dev/null || true

    # Network settings that survive power cuts (found in test Z-6): move the
    # Wi-Fi profile out of netplan, which NetworkManager rewrites at every
    # boot, into NetworkManager's own folder; then a check before networking
    # starts at every boot puts back any network file a cut has damaged.
    if command -v nmcli >/dev/null 2>&1; then
        PYTHONPATH=/opt/koikeep-camera python3 -m agent.netguard migrate || echo "Couldn't move the network profiles (the boot check still protects them)."
    fi
    PYTHONPATH=/opt/koikeep-camera python3 -m agent.netguard check
    install -m 644 "$HERE/systemd/koikeep-network-guard.service" /etc/systemd/system/koikeep-network-guard.service
    systemctl daemon-reload
    systemctl enable koikeep-network-guard >/dev/null

    # cloud-init has done its one job (Imager's settings, on the first boot)
    # but still runs at every boot and rewrites /etc/hosts. Turn it off.
    if [ -d /etc/cloud ] && [ -e /var/lib/cloud/instance/boot-finished ] && [ ! -e /etc/cloud/cloud-init.disabled ]; then
        printf '# KoiKeep camera box: first-boot setup is done; stop rewriting files at every boot.\n' \
            > /etc/cloud/cloud-init.disabled
    fi

    # Debian security updates only, installed automatically. A reboot, if an
    # update needs one, happens at 04:00.
    dpkg -s unattended-upgrades >/dev/null 2>&1 || apt_install unattended-upgrades
    cat > /etc/apt/apt.conf.d/52koikeep-camera <<'EOF'
// KoiKeep camera box: install Debian security updates on their own.
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
#clear Unattended-Upgrade::Origins-Pattern;
Unattended-Upgrade::Origins-Pattern {
        "origin=Debian,codename=${distro_codename},label=Debian-Security";
        "origin=Debian,codename=${distro_codename}-security,label=Debian-Security";
};
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "04:00";
EOF
fi

install -m 644 "$HERE/systemd/koikeep-camera.service" /etc/systemd/system/koikeep-camera.service
systemctl daemon-reload
systemctl enable koikeep-camera >/dev/null
systemctl restart koikeep-camera
sleep 2
# Not `systemctl status`: its process list shows FFmpeg's command line, and
# that holds the camera's RTSP address with its login.
echo "koikeep-camera: $(systemctl is-active koikeep-camera)"
journalctl -u koikeep-camera -n 3 --no-pager -o cat 2>/dev/null || true

PORT="$(conf_get SETUP_PORT)"
SUFFIX=""
[ "$PORT" = 80 ] || SUFFIX=":$PORT"
IP="$(hostname -I | awk '{print $1}')"
echo
echo "Camera box agent $VERSION is running."
echo "Open its setup page from a phone or computer on the same Wi-Fi:"
if [ "$BENCH" = 0 ] && systemctl is-active --quiet avahi-daemon 2>/dev/null; then
    echo "  http://$(hostname).local$SUFFIX/"
    echo "or, if that name doesn't open:"
fi
echo "  http://$IP$SUFFIX/"
