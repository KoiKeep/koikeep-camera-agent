"""Keep the box's network settings safe from power cuts.

Found in C0.2 test Z-6 (2026-12-05): a power cut about a minute after boot
left both Wi-Fi profiles in /etc/netplan empty or zero-filled. NetworkManager
on Raspberry Pi OS keeps a profile that came from Imager (through cloud-init
and netplan) as /etc/netplan/90-NM-<uuid>.yaml and rewrites it when Wi-Fi
comes up, every boot. The box booted fine but never joined Wi-Fi again.

Two commands (run as root):

  python3 -m agent.netguard migrate   (install.sh)
      Moves every netplan-made profile into NetworkManager's own folder
      (/etc/NetworkManager/system-connections), with the same id and
      settings, and sets the netplan files aside. NetworkManager doesn't
      rewrite its own files when a connection comes up.

  python3 -m agent.netguard check     (koikeep-network-guard.service, every boot,
                                       before NetworkManager starts)
      Keeps a copy of each healthy network file. A file found empty,
      zero-filled or missing its header is put back from the copy; with no
      copy it's moved aside, so one broken file can't stop netplan from
      reading the others.
"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
from typing import Callable

BACKUP = "/var/lib/koikeep-network-guard"
KEYFILES = "/etc/NetworkManager/system-connections"
NETPLAN = "/etc/netplan"
GENERATED = "/run/NetworkManager/system-connections"

# (folder or file, a marker every healthy file contains)
WATCHED = [
    (KEYFILES, b"[connection]"),
    (NETPLAN, b"network:"),
    ("/etc/hosts", b"localhost"),
]

Log = Callable[[str], None]


def healthy(data: bytes, marker: bytes) -> bool:
    return bool(data.strip()) and b"\0" not in data and marker in data


def _read(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _fsync_dir(directory: str) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_durably(path: str, data: bytes, mode: int = 0o600) -> None:
    """Temp file, fsync, rename, fsync the folder: after a power cut the
    file is either the old one or the new one, never empty."""
    directory = os.path.dirname(path) or "."
    tmp = os.path.join(directory, f".{os.path.basename(path)}.koikeep-tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, data)
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    _fsync_dir(directory)


def _files(target: str) -> list[str]:
    if os.path.isfile(target):
        return [target]
    if not os.path.isdir(target):
        return []
    return sorted(
        os.path.join(target, name) for name in os.listdir(target)
        if not name.startswith(".") and os.path.isfile(os.path.join(target, name))
    )


def _store_for(backup: str, target: str) -> str:
    return os.path.join(backup, target.strip("/").replace("/", "_"))


def check(watched=WATCHED, backup: str = BACKUP, log: Log = print) -> dict:
    """Repair broken network files from their copies; refresh the copies."""
    report = {"restored": [], "set_aside": [], "saved": [], "forgotten": []}
    for target, marker in watched:
        store = _store_for(backup, target)
        os.makedirs(store, mode=0o700, exist_ok=True)
        live = _files(target)
        names = {os.path.basename(p) for p in live}
        for path in live:
            name = os.path.basename(path)
            copy = os.path.join(store, name)
            data = _read(path)
            mode = os.stat(path).st_mode & 0o777
            if healthy(data, marker):
                if not os.path.exists(copy) or _read(copy) != data:
                    write_durably(copy, data)
                    report["saved"].append(path)
                continue
            if os.path.exists(copy) and healthy(_read(copy), marker):
                write_durably(path, _read(copy), mode)
                report["restored"].append(path)
                log(f"{path} was damaged ({len(data)} bytes); put back from the saved copy")
            elif not os.path.isfile(target):
                aside = os.path.join(backup, "set-aside")
                os.makedirs(aside, mode=0o700, exist_ok=True)
                shutil.move(path, os.path.join(aside, name))
                report["set_aside"].append(path)
                log(f"{path} was damaged and has no saved copy; moved to {aside}")
            else:
                log(f"{path} is damaged and has no saved copy")
        # A file removed on purpose (a forgotten network) loses its copy too.
        for name in os.listdir(store):
            if name not in names:
                os.unlink(os.path.join(store, name))
                report["forgotten"].append(name)
        _fsync_dir(store)
    return report


def _keyfile_value(text: str, section: str, key: str) -> str | None:
    current = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
        elif current == section and line.startswith(f"{key}="):
            return line.split("=", 1)[1]
    return None


def migrate(netplan: str = NETPLAN, generated: str = GENERATED, keyfiles: str = KEYFILES,
            backup: str = BACKUP, run: Callable[[list[str]], None] | None = None, log: Log = print) -> list[str]:
    """Copy netplan-made profiles into NetworkManager's own folder, set the
    netplan files aside, and have netplan and NetworkManager reread."""
    run = run or (lambda cmd: subprocess.run(cmd, check=True, capture_output=True))
    yamls = [p for p in _files(netplan) if p.endswith((".yaml", ".yml"))]
    profiles = sorted(glob.glob(os.path.join(generated, "netplan-*.nmconnection")))
    if not yamls:
        return []
    if not profiles:
        log("netplan files found but no profiles made from them; leaving them alone")
        return []
    if not all(healthy(_read(p), b"network:") for p in yamls):
        log("a netplan file is damaged; leaving the netplan files alone (the boot check repairs it)")
        return []

    moved = []
    for path in profiles:
        data = _read(path)
        uuid = _keyfile_value(data.decode("utf-8", "replace"), "connection", "uuid")
        if not uuid or not healthy(data, b"[connection]"):
            log(f"{path} doesn't look like a full profile; leaving the netplan files alone")
            return []
        dest = os.path.join(keyfiles, f"koikeep-{uuid}.nmconnection")
        write_durably(dest, data, 0o600)
        moved.append(dest)

    aside = os.path.join(backup, "netplan-moved")
    os.makedirs(aside, mode=0o700, exist_ok=True)
    for path in yamls:
        shutil.move(path, os.path.join(aside, os.path.basename(path)))
    _fsync_dir(netplan)
    run(["netplan", "generate"])
    run(["nmcli", "connection", "reload"])
    for dest in moved:
        log(f"Network profile moved to {dest}")
    log(f"The netplan files are kept in {aside}")
    return moved


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "check"
    if command == "check":
        report = check()
        print(f"network files: {len(report['restored'])} restored, {len(report['set_aside'])} set aside, "
              f"{len(report['saved'])} copies updated")
    elif command == "migrate":
        migrate()
    else:
        print("usage: python3 -m agent.netguard check | migrate", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
