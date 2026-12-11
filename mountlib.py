"""Shared SSHFS mount logic used by app.py (service) and bin/sshfsctl (CLI).

Design rules:
- One code path builds the sshfs command for every host (no per-alias drift).
- Canonical keepalive/reconnect options are always applied; per-section
  ``options`` from the config file are appended on top.
- Health = a real readdir on the mount point, not just /proc/mounts.
- Mount process matching uses exact argument equality, not regex prefixes.
"""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import threading
import time
from configparser import ConfigParser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

DEFAULT_CONFIG_FILE = os.environ.get(
    "SSHFS_MONITOR_CONF",
    str(Path(__file__).resolve().parent / "sshfs_connections.conf"),
)

# Applied to every mount. ControlMaster=no is deliberate: sshfs must not ride on
# a multiplexed master socket, because a dead master would kill the mount and
# sshfs would not notice.
BASE_OPTIONS = [
    "reconnect",
    "ServerAliveInterval=15",
    "ServerAliveCountMax=4",
    "ConnectTimeout=10",
    "TCPKeepAlive=yes",
    "allow_other",
    "follow_symlinks",
    "transform_symlinks",
    "StrictHostKeyChecking=no",
    "ControlMaster=no",
    "ControlPath=none",
]


class MountError(RuntimeError):
    """Raised when an sshfs mount operation fails."""


@dataclass
class Section:
    """One [section] of sshfs_connections.conf, with defaults applied."""

    name: str
    mount_point: str
    remote_user: str = ""
    remote_host: str = ""
    remote_port: str = "22"
    remote_path: str = "/"
    options: str = ""
    autostart: bool = False


@dataclass
class ProbeResult:
    healthy: bool
    errno: Optional[int] = None
    detail: str = ""


def read_config(path: Optional[str] = None) -> ConfigParser:
    config = ConfigParser()
    config.read(path or DEFAULT_CONFIG_FILE)
    return config


def parse_options(raw: str) -> list[str]:
    if not raw:
        return []
    return [o.strip() for o in raw.split(",") if o.strip()]


def get_section(cfg: ConfigParser, name: str) -> Section:
    sec = Section(name=name, mount_point="")
    if name not in cfg:
        raise MountError(f"Section '{name}' not found in config")
    item = cfg[name]
    sec.mount_point = item.get("mount_point", "").strip()
    sec.remote_user = item.get("remote_user", "").strip()
    sec.remote_host = item.get("remote_host", "").strip()
    sec.remote_port = item.get("remote_port", "22").strip() or "22"
    sec.remote_path = item.get("remote_path", "/").strip() or "/"
    sec.options = item.get("options", "").strip()
    sec.autostart = item.getboolean("autostart", fallback=False)
    if not sec.mount_point:
        raise MountError(f"Section '{name}' has no mount_point")
    return sec


def build_mount_command(sec: Section, sudo: bool = False) -> list[str]:
    """Build the sshfs command line. sshfs daemonizes itself on success."""
    cmd: list[str] = ["sudo", "sshfs"] if sudo else ["sshfs"]
    cmd += ["-p", sec.remote_port]
    opts = BASE_OPTIONS + parse_options(sec.options)
    for opt in opts:
        cmd += ["-o", opt]
    cmd.append(f"{sec.remote_user}@{sec.remote_host}:{sec.remote_path}")
    cmd.append(sec.mount_point)
    return cmd


def is_mounted(mount_point: str) -> bool:
    """Exact match of the mount point in /proc/mounts (no resolve(): can hang)."""
    target = os.path.normpath(mount_point)
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and os.path.normpath(parts[1]) == target:
                    return True
    except OSError:
        return False
    return False


def find_sshfs_pids(mount_point: str) -> list[int]:
    """PIDs of sshfs processes whose argv contains mount_point as an exact arg."""
    target = os.path.normpath(mount_point)
    pids: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                raw = f.read()
        except OSError:
            continue
        args = [a.decode("utf-8", errors="replace") for a in raw.split(b"\0") if a]
        if not args or os.path.basename(args[0]) != "sshfs":
            continue
        if any(os.path.normpath(a) == target for a in args):
            pids.append(int(entry))
    return pids


def kill_pids(pids: list[int], sig: int = signal.SIGKILL) -> list[int]:
    killed: list[int] = []
    for pid in pids:
        try:
            os.kill(pid, sig)
            killed.append(pid)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
    return killed


def unmount(mount_point: str) -> bool:
    """fusermount3 -u -z, then fusermount -u -z, then umount -l."""
    for cmd in (
        ["fusermount3", "-u", "-z", mount_point],
        ["fusermount", "-u", "-z", mount_point],
        ["umount", "-l", mount_point],
    ):
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=15)
            if res.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            continue
    return False


def cleanup_mount(mount_point: str) -> None:
    """Kill sshfs processes for this exact mount point, then lazy-unmount."""
    pids = find_sshfs_pids(mount_point)
    if pids:
        kill_pids(pids)
        time.sleep(0.5)
    unmount(mount_point)


def ensure_mount_dir(mount_point: str) -> None:
    """Create the mount point dir; clear a broken FUSE endpoint first."""
    try:
        st = os.stat(mount_point)
        if not os.path.isdir(mount_point) or not (st.st_mode & 0o040000):
            raise MountError(f"{mount_point} exists but is not a directory")
        return
    except OSError as e:
        if e.errno not in (2, 107, 5, 6, 121):  # ENOENT/ENOTCONN/EIO/ENXIO/EREMOTEIO
            raise
        if e.errno != 2:
            cleanup_mount(mount_point)
    os.makedirs(mount_point, exist_ok=True)


def probe_health(mount_point: str, timeout: float = 3.0) -> ProbeResult:
    """Real health check: readdir inside a thread with a hard timeout.

    A dead FUSE mount makes any syscall block forever; /proc/mounts still
    shows it, so we must actually touch the filesystem.
    """
    if not is_mounted(mount_point):
        return ProbeResult(healthy=False, errno=2, detail="not in /proc/mounts")

    result: dict = {}

    def _scan() -> None:
        try:
            with os.scandir(mount_point) as it:
                for _ in it:
                    break  # one entry is enough to prove liveness
            result["ok"] = True
        except OSError as e:
            result["errno"] = e.errno
        except Exception as e:  # noqa: BLE001
            result["errno"] = None
            result["detail"] = str(e)

    t = threading.Thread(target=_scan, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return ProbeResult(healthy=False, detail=f"timeout after {timeout}s")
    if result.get("ok"):
        return ProbeResult(healthy=True)
    errno = result.get("errno")
    return ProbeResult(
        healthy=False, errno=errno, detail=result.get("detail", f"errno={errno}")
    )


def do_mount(sec: Section, sudo: bool = False) -> None:
    """Mount synchronously; raises MountError with stderr on failure.

    sshfs daemonizes on success and the forked child keeps inherited
    stdout/stderr fds open, so we must not wait for pipe EOF (communicate()
    would hang). Use a temp file and wait for process exit instead.
    """
    ensure_mount_dir(sec.mount_point)
    if is_mounted(sec.mount_point):
        return
    cmd = build_mount_command(sec, sudo=sudo)

    def _run() -> tuple[int, str]:
        with tempfile.TemporaryFile() as ef:
            proc = subprocess.Popen(cmd, stdout=ef, stderr=subprocess.STDOUT)
            try:
                rc = proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise MountError("mount timed out after 60s")
            ef.seek(0)
            return rc, ef.read().decode("utf-8", errors="replace").strip()

    rc, err = _run()
    if rc != 0:
        # A stale endpoint can make sshfs fail; clean and retry once.
        if "transport endpoint is not connected" in err.lower():
            cleanup_mount(sec.mount_point)
            time.sleep(1)
            rc, err = _run()
        if rc != 0:
            raise MountError(err or f"sshfs exited with {rc}")


def do_umount(mount_point: str) -> None:
    if not is_mounted(mount_point):
        return
    if not unmount(mount_point):
        raise MountError(f"failed to unmount {mount_point}")


@dataclass
class DoctorRow:
    name: str
    mount_point: str
    mounted: bool = False
    healthy: bool = False
    errno: Optional[int] = None
    detail: str = ""
    stale_controls: list[str] = field(default_factory=list)
