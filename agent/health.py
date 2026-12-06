"""The box's own health, for `koikeep-camera status` and the check-in's
diagnostics. Most of it is read from /proc and /sys. The throttle flags come
from `vcgencmd get_throttled` (the service runs in the `video` group for it).
A value the box can't read is None.
"""
from __future__ import annotations

import socket
import subprocess
from typing import Callable, Optional

PROC_UPTIME = "/proc/uptime"
PROC_MEMINFO = "/proc/meminfo"
PROC_WIRELESS = "/proc/net/wireless"
THERMAL = "/sys/class/thermal/thermal_zone0/temp"

# Bits of the throttle flags: now (0–3) and since boot (16–19).
FLAGS = {
    0: "undervoltage", 1: "freq_capped", 2: "throttled", 3: "soft_temp_limit",
    16: "undervoltage_since_boot", 17: "freq_capped_since_boot",
    18: "throttled_since_boot", 19: "soft_temp_limit_since_boot",
}


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="ascii") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def uptime_s(path: str = PROC_UPTIME) -> Optional[int]:
    text = _read(path)
    try:
        return int(float(text.split()[0])) if text else None
    except (ValueError, IndexError):
        return None


def mem_available_mb(path: str = PROC_MEMINFO) -> Optional[int]:
    text = _read(path) or ""
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            try:
                return int(line.split()[1]) // 1024
            except (ValueError, IndexError):
                return None
    return None


def cpu_temp_c(path: str = THERMAL) -> Optional[float]:
    text = _read(path)
    try:
        return round(int(text.strip()) / 1000, 1) if text else None
    except ValueError:
        return None


def wifi_signal_dbm(path: str = PROC_WIRELESS) -> Optional[int]:
    """The signal level of the first wireless interface, from /proc/net/wireless."""
    text = _read(path) or ""
    for line in text.splitlines()[2:]:
        parts = line.split()
        if len(parts) >= 4 and parts[0].endswith(":"):
            try:
                return int(float(parts[3].rstrip(".")))
            except ValueError:
                return None
    return None


def _vcgencmd_throttled() -> Optional[str]:
    try:
        result = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def throttle_flags(read: Callable[[], Optional[str]] = _vcgencmd_throttled) -> Optional[list[str]]:
    """'throttled=0x50005' → the names of the flags that are set."""
    text = (read() or "").strip()
    if not text.startswith("throttled="):
        return None
    try:
        value = int(text.split("=", 1)[1], 16)
    except ValueError:
        return None
    return [name for bit, name in FLAGS.items() if value & (1 << bit)]


def snapshot() -> dict:
    return {
        "hostname": socket.gethostname(),
        "uptime_s": uptime_s(),
        "mem_available_mb": mem_available_mb(),
        "cpu_temp_c": cpu_temp_c(),
        "wifi_signal_dbm": wifi_signal_dbm(),
        "throttle_flags": throttle_flags(),
    }
