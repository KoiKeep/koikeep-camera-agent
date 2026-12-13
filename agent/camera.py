"""Finding the camera on the home network and checking its login.

Barlus / Xiongmai cameras serve RTSP on 554 with the login in the path:
  rtsp://HOST:554/user=USER&password=PASS&channel=1&stream=0.sdp?
and ONVIF (WS-Discovery) on 8899. Routers hand them a new address on every
reboot or lease renewal (seen three times on 2026-11-29), so the box keeps the
camera's MAC address and follows it to its new address.
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import subprocess
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from . import source as src

RTSP_PORT = 554
WS_DISCOVERY = ("239.255.255.250", 3702)
_MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")


def rtsp_url(host: str, user: str, password: str, stream: int) -> str:
    q = lambda s: urllib.parse.quote(s, safe="")  # noqa: E731
    return f"rtsp://{host}:{RTSP_PORT}/user={q(user)}&password={q(password)}&channel=1&stream={int(stream)}.sdp?"


def redact(text: str) -> str:
    """Remove any RTSP/RTMP URL (logins, stream keys) from text meant for logs."""
    return re.sub(r"(rtsps?|rtmps?)://\S+", r"\1://***", text)


def local_ipv4() -> Optional[str]:
    """The address this box uses on the home network (no packet is sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def is_private(ip: str) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return address.is_private or address.is_loopback


def port_open(host: str, port: int = RTSP_PORT, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def parse_arp(text: str) -> dict[str, str]:
    """/proc/net/arp -> {ip: mac} for complete entries."""
    table = {}
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 4 and _MAC_RE.match(parts[3].lower()) and parts[3] != "00:00:00:00:00:00":
            table[parts[0]] = parts[3].lower()
    return table


def arp_table() -> dict[str, str]:
    try:
        with open("/proc/net/arp", encoding="ascii") as f:
            return parse_arp(f.read())
    except OSError:
        return {}


def mac_of(ip: str) -> str:
    return arp_table().get(ip, "")


def ws_discovery_probe() -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
        'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
        'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
        f"<e:Header><w:MessageID>uuid:{uuid.uuid4()}</w:MessageID>"
        "<w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>"
        "<w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>"
        "<e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body></e:Envelope>"
    ).encode()


def onvif_hosts(timeout: float = 2.0) -> set[str]:
    """Cameras that answer an ONVIF WS-Discovery probe."""
    found: set[str] = set()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.settimeout(timeout)
        s.sendto(ws_discovery_probe(), WS_DISCOVERY)
        while True:
            try:
                _, (ip, _) = s.recvfrom(65535)
            except socket.timeout:
                break
            if is_private(ip):
                found.add(ip)
    except OSError:
        pass
    finally:
        s.close()
    return found


def scan_rtsp(local_ip: Optional[str] = None) -> list[str]:
    """Hosts on this box's /24 with port 554 open, plus ONVIF responders."""
    local_ip = local_ip or local_ipv4()
    if not local_ip:
        return []
    network = ipaddress.ip_network(f"{local_ip}/24", strict=False)
    hosts = [str(h) for h in network.hosts() if str(h) != local_ip]
    with ThreadPoolExecutor(max_workers=64) as pool:
        open_hosts = {h for h, ok in zip(hosts, pool.map(lambda h: port_open(h, timeout=0.6), hosts)) if ok}
    open_hosts |= {h for h in onvif_hosts() if port_open(h)}
    return sorted(open_hosts, key=lambda h: tuple(int(p) for p in h.split(".")))


def follow(host: str, mac: str, local_ip: Optional[str] = None) -> Optional[str]:
    """The camera's current address: its saved one if it still answers as the
    same MAC, otherwise wherever that MAC is now. None if it can't be found."""
    if port_open(host) and (not mac or mac_of(host) in ("", mac)):
        return host
    if not mac:
        return None
    for candidate in scan_rtsp(local_ip):
        if mac_of(candidate) == mac:
            return candidate
    return None


def check_login(ffprobe: str, host: str, user: str, password: str, stream: int, workdir: str,
                timeout: float = 15.0) -> str:
    """"ok", "bad_login" or "unreachable", by asking the camera for its stream.
    The address with the login goes to ffprobe in a private file (source.py)."""
    path = os.path.join(workdir, "check.ffconcat")
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", *src.input_args(rtsp_url(host, user, password, stream), path, 8_000_000),
             "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError):
        return "unreachable"
    finally:
        src.remove(path)
    if result.returncode == 0 and result.stdout.strip():
        return "ok"
    err = result.stderr.lower()
    if "401" in err or "unauthorized" in err or "403" in err:
        return "bad_login"
    # Xiongmai cameras often just close the connection on a wrong password.
    return "bad_login" if port_open(host) else "unreachable"
