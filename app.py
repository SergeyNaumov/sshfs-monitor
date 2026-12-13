"""SSHFS Monitor — FastAPI service that mounts and keeps SSHFS mounts healthy.

Key invariants (see AGENTS.md):
- Every mount goes through one code path (mountlib.build_mount_command).
- A section is monitored only while it is "desired" (mounted via API, autostart,
  or adopted at startup). Explicit umount stops monitoring for it.
- Health = real readdir with a timeout, never just /proc/mounts.
- Recovery uses exponential backoff with jitter; never a tight loop.
"""

from __future__ import annotations

import asyncio
import logging
import random
import tempfile
import time
from dataclasses import dataclass, field
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

import mountlib
from mountlib import MountError, ProbeResult, Section, read_config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("sshfs-monitor")

CHECK_INTERVAL = 5.0        # seconds between full sweeps
BACKOFF_BASE = 30.0         # first retry delay after a failure
BACKOFF_MAX = 300.0         # cap for exponential backoff
# Servers with anti-bruteforce policing (iptables recent: >=4 NEW conns/60 s per
# source IP) DROP the client IP, and every retry refreshes that window. One
# failed connect already emits 4 SYN retransmits within ConnectTimeout=10, which
# is enough to trip the rule, so after a connection-level failure we wait well
# past the window (~60 s) plus the retransmit tail (~10 s).
RECENT_WINDOW_COOLDOWN = 130.0
CONNECTION_ERRORS = (
    "connection reset",
    "timed out",
    "connection refused",
    "no route to host",
    "network is unreachable",
    "broken pipe",
)
HEALTH_TIMEOUT = 3.0        # per-mount readdir timeout
MOUNT_TIMEOUT = 60.0        # subprocess timeout for a mount attempt


@dataclass
class SectionState:
    desired: bool = False          # we are responsible for keeping it mounted
    healthy: Optional[bool] = None
    attempts: int = 0
    next_retry: float = 0.0        # monotonic deadline
    last_error: str = ""
    last_check: float = 0.0
    mounted_since: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


app = FastAPI(title="sshfs-monitor")
app.mount("/static", StaticFiles(directory="static"), name="static")

STATES: dict[str, SectionState] = {}
START_TIME = time.monotonic()


def state_for(name: str) -> SectionState:
    st = STATES.get(name)
    if st is None:
        st = SectionState()
        STATES[name] = st
    return st


def backoff_delay(attempts: int) -> float:
    """Exponential backoff with jitter: base * 2^attempts, capped, +/-25%."""
    delay = min(BACKOFF_BASE * (2 ** attempts), BACKOFF_MAX)
    return delay * random.uniform(0.75, 1.25)


def is_connection_error(message: str) -> bool:
    """True when a failure looks like the network/endpoint, not the mount setup."""
    msg = (message or "").lower()
    return any(token in msg for token in CONNECTION_ERRORS)


async def check_section(name: str) -> ProbeResult:
    """Probe one mount point off the event loop."""
    cfg = read_config()
    try:
        sec = mountlib.get_section(cfg, name)
    except MountError as e:
        return ProbeResult(healthy=False, detail=str(e))
    return await asyncio.to_thread(mountlib.probe_health, sec.mount_point, HEALTH_TIMEOUT)


async def mount_section(name: str) -> dict:
    """Single mount path for API and recovery. Idempotent."""
    st = state_for(name)
    async with st.lock:
        cfg = read_config()
        try:
            sec = mountlib.get_section(cfg, name)
        except MountError as e:
            raise HTTPException(status_code=404, detail=str(e))

        probe = await asyncio.to_thread(mountlib.probe_health, sec.mount_point, HEALTH_TIMEOUT)
        if probe.healthy and mountlib.is_mounted(sec.mount_point):
            st.desired = True
            st.healthy = True
            st.attempts = 0
            st.last_error = ""
            st.mounted_since = st.mounted_since or time.monotonic()
            return {"status": "already_mounted", "section": name, "mount_point": sec.mount_point}

        # Clean any broken endpoint / zombie sshfs before mounting.
        await asyncio.to_thread(mountlib.cleanup_mount, sec.mount_point)
        await asyncio.sleep(0.5)
        await asyncio.to_thread(mountlib.ensure_mount_dir, sec.mount_point)

        cmd = mountlib.build_mount_command(sec, sudo=False)
        logger.info("mount %s: %s", name, " ".join(cmd))
        # sshfs daemonizes on success; a forked child keeps inherited stdout/stderr
        # fds open, so communicate() would hang. Use a temp file and wait for exit.
        errfile = tempfile.TemporaryFile()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=errfile,
                stderr=asyncio.subprocess.STDOUT,
            )
            await asyncio.wait_for(proc.wait(), timeout=MOUNT_TIMEOUT)
            rc = proc.returncode
            errfile.seek(0)
            err = errfile.read().decode("utf-8", errors="replace").strip()
        except asyncio.TimeoutError:
            st.attempts += 1
            st.last_error = "mount timed out"
            raise HTTPException(status_code=504, detail=f"{name}: mount timed out")
        finally:
            errfile.close()

        if rc != 0:
            st.attempts += 1
            st.last_error = err
            logger.error("mount %s failed: %s", name, err)
            # Stale endpoint: clean once and let the backoff loop retry.
            if "transport endpoint is not connected" in err.lower():
                await asyncio.to_thread(mountlib.cleanup_mount, sec.mount_point)
            raise HTTPException(status_code=500, detail=f"{name}: {err or 'mount failed'}")

        await asyncio.sleep(0.5)
        probe = await asyncio.to_thread(mountlib.probe_health, sec.mount_point, HEALTH_TIMEOUT)
        if not probe.healthy:
            st.attempts += 1
            st.last_error = f"mounted but unhealthy: {probe.detail}"
            logger.warning("%s mounted but unhealthy: %s", name, probe.detail)
            raise HTTPException(status_code=500, detail=f"{name}: mounted but not responding")

        st.desired = True
        st.healthy = True
        st.attempts = 0
        st.last_error = ""
        st.mounted_since = time.monotonic()
        logger.info("mounted %s -> %s", name, sec.mount_point)
        return {"status": "success", "section": name, "mount_point": sec.mount_point}


async def unmount_section(name: str) -> dict:
    st = state_for(name)
    async with st.lock:
        cfg = read_config()
        try:
            sec = mountlib.get_section(cfg, name)
        except MountError as e:
            raise HTTPException(status_code=404, detail=str(e))
        st.desired = False  # explicit umount stops monitoring
        if not mountlib.is_mounted(sec.mount_point):
            return {"status": "not_mounted", "section": name}
        ok = await asyncio.to_thread(mountlib.unmount, sec.mount_point)
        if not ok:
            raise HTTPException(status_code=500, detail=f"{name}: unmount failed")
        st.healthy = None
        st.mounted_since = 0.0
        logger.info("unmounted %s", name)
        return {"status": "success", "section": name}


async def recover_section(name: str) -> None:
    """Backoff-guarded remount attempt for a desired-but-unhealthy section."""
    st = state_for(name)
    now = time.monotonic()
    if now < st.next_retry:
        return
    delay = backoff_delay(st.attempts)
    st.next_retry = now + delay
    logger.warning("recovering %s (attempt %d, next retry in ~%.0fs)", name, st.attempts + 1, delay)
    try:
        await mount_section(name)
        logger.info("%s recovered", name)
    except HTTPException as e:
        st.last_error = str(e.detail)
        # Endpoint-level failure: give the server's "4 NEW conns / 60 s"
        # window time to expire instead of refreshing the ban right away.
        if is_connection_error(st.last_error):
            delay = max(delay, RECENT_WINDOW_COOLDOWN)
            st.next_retry = time.monotonic() + delay
        logger.error("recover %s failed: %s (next retry in ~%.0fs)", name, e.detail, delay)
    except Exception as e:  # noqa: BLE001
        st.attempts += 1
        st.last_error = str(e)
        logger.exception("recover %s crashed: %s", name, e)


async def sweep() -> None:
    """One monitoring pass over all config sections."""
    cfg = read_config()
    names = list(cfg.sections())

    # Probe every desired section concurrently.
    probes = await asyncio.gather(*(check_section(n) for n in names))

    for name, probe in zip(names, probes):
        st = state_for(name)
        st.last_check = time.monotonic()
        mounted = mountlib.is_mounted(_mount_point_of(cfg, name)) if _mount_point_of(cfg, name) else False
        st.healthy = probe.healthy

        if probe.healthy:
            if st.attempts:
                logger.info("%s healthy again after %d attempts", name, st.attempts)
            st.attempts = 0
            st.last_error = ""
            st.next_retry = 0.0
            if mounted and not st.mounted_since:
                st.mounted_since = time.monotonic()
            continue

        # Unhealthy: only act on sections we are responsible for.
        if st.desired or mounted:
            st.desired = True
            await recover_section(name)


def _mount_point_of(cfg, name: str) -> Optional[str]:
    try:
        return mountlib.get_section(cfg, name).mount_point
    except MountError:
        return None


async def periodic_check() -> None:
    logger.info("periodic_check started (interval=%.0fs)", CHECK_INTERVAL)
    while True:
        try:
            await sweep()
        except Exception as e:  # noqa: BLE001
            logger.exception("sweep failed: %s", e)
        await asyncio.sleep(CHECK_INTERVAL)


async def adopt_on_startup() -> None:
    """Adopt healthy mounts that exist at startup; mount autostart sections."""
    cfg = read_config()
    for name in cfg.sections():
        st = state_for(name)
        sec = mountlib.get_section(cfg, name)
        probe = await asyncio.to_thread(mountlib.probe_health, sec.mount_point, HEALTH_TIMEOUT)
        if probe.healthy:
            st.desired = True
            st.healthy = True
            st.mounted_since = time.monotonic()
            logger.info("adopted existing healthy mount %s -> %s", name, sec.mount_point)
        elif sec.autostart:
            try:
                await mount_section(name)
                logger.info("autostart mounted %s", name)
            except HTTPException as e:
                st.last_error = str(e.detail)
                logger.error("autostart %s failed: %s", name, e.detail)


@app.on_event("startup")
async def startup_event() -> None:
    asyncio.create_task(adopt_on_startup())
    asyncio.create_task(periodic_check())


# ------------------------------- API ---------------------------------


def _section_status(name: str) -> dict:
    cfg = read_config()
    try:
        sec = mountlib.get_section(cfg, name)
    except MountError as e:
        raise HTTPException(status_code=404, detail=str(e))
    st = state_for(name)
    probe = mountlib.probe_health(sec.mount_point, HEALTH_TIMEOUT)
    return {
        "section": name,
        "mount_point": sec.mount_point,
        "remote": f"{sec.remote_user}@{sec.remote_host}:{sec.remote_port}{sec.remote_path}",
        "in_proc_mounts": mountlib.is_mounted(sec.mount_point),
        "healthy": probe.healthy,
        "errno": probe.errno,
        "detail": probe.detail,
        "desired": st.desired,
        "attempts": st.attempts,
        "last_error": st.last_error,
    }


@app.get("/connections")
async def list_connections() -> dict:
    cfg = read_config()
    out = {}
    for name in sorted(cfg.sections()):
        try:
            sec = mountlib.get_section(cfg, name)
        except MountError:
            continue
        st = state_for(name)
        out[name] = {
            "mount_point": sec.mount_point,
            "mounted": mountlib.is_mounted(sec.mount_point),
            "healthy": st.healthy,
            "desired": st.desired,
            "attempts": st.attempts,
            "last_error": st.last_error,
        }
    return out


@app.get("/connections/autocomplete")
async def autocomplete_connections(query: str) -> dict:
    cfg = read_config()
    matches = [s for s in cfg.sections() if query.lower() in s.lower()]
    return {"matches": sorted(matches)}


@app.post("/connections/{section}/mount")
async def mount_connection(section: str) -> dict:
    return await mount_section(section)


@app.post("/connections/{section}/remount")
async def remount_connection(section: str) -> dict:
    cfg = read_config()
    try:
        sec = mountlib.get_section(cfg, section)
    except MountError as e:
        raise HTTPException(status_code=404, detail=str(e))
    await asyncio.to_thread(mountlib.cleanup_mount, sec.mount_point)
    await asyncio.sleep(0.5)
    return await mount_section(section)


@app.post("/connections/{section}/umount")
async def unmount_connection(section: str) -> dict:
    return await unmount_section(section)


@app.get("/connections/{section}/status")
async def connection_status(section: str) -> dict:
    return _section_status(section)


@app.get("/health")
async def health() -> dict:
    cfg = read_config()
    sections = {}
    degraded = False
    for name in sorted(cfg.sections()):
        try:
            sec = mountlib.get_section(cfg, name)
        except MountError:
            continue
        st = state_for(name)
        mounted = mountlib.is_mounted(sec.mount_point)
        entry = {
            "mounted": mounted,
            "desired": st.desired,
            "healthy": st.healthy,
            "attempts": st.attempts,
            "last_error": st.last_error,
        }
        sections[name] = entry
        if st.desired and not mounted:
            degraded = True
    return {
        "status": "degraded" if degraded else "ok",
        "uptime_sec": round(time.monotonic() - START_TIME, 1),
        "sections": sections,
    }


@app.get("/debug/mounts")
async def debug_mounts() -> list[dict]:
    cfg = read_config()
    out = []
    for name in sorted(cfg.sections()):
        try:
            sec = mountlib.get_section(cfg, name)
        except MountError:
            continue
        probe = await asyncio.to_thread(mountlib.probe_health, sec.mount_point, HEALTH_TIMEOUT)
        st = state_for(name)
        out.append({
            "section": name,
            "mount_point": sec.mount_point,
            "in_proc_mounts": mountlib.is_mounted(sec.mount_point),
            "healthy": probe.healthy,
            "errno": probe.errno,
            "desired": st.desired,
            "attempts": st.attempts,
        })
    return out


@app.get("/")
async def read_root() -> dict:
    return {"message": "Go to /static/index.html or /health"}
