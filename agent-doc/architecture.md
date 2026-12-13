# Architecture

## Components

```
                 INI config (sshfs_connections.conf)
                        |
        +---------------+----------------+
        |                                |
   app.py (FastAPI, root, :8000)      bin/sshfsctl (CLI, any user)
        |                                |
        +-----------> mountlib.py <--------+
                        |
                sshfs child processes -> /mnt/* FUSE mounts
```

Everything that touches a mount goes through `mountlib`. The API and the
CLI share the same command builder, so behaviour is identical.

## app.py state machine

Per-section state (`MountState`): `desired`, `mounted`, `healthy`,
`attempts`, `last_error`. One asyncio lock per section prevents concurrent
mount/recover operations on the same section.

States a section can be in:

- **not desired**: never mounted, or explicitly umounted. No monitoring.
- **desired + healthy**: mount alive, probe passes.
- **desired + dead**: probe failed (ENOTCONN/ENOENT) or mount vanished.
  The periodic checker schedules recovery with exponential backoff.

## Request flow

1. `POST /connections/{name}/mount` -> `mount_section()`:
   - acquire section lock;
   - `cleanup_mount` (lazy-umount stale endpoint, kill zombie sshfs pids);
   - `ensure_mount_dir`;
   - run `build_mount_command` as a subprocess, capture output to a temp
     file (sshfs daemonizes; pipes would hang on communicate());
   - on success mark desired=true, attempts=0.
2. `POST /connections/{name}/umount` -> unmount, set desired=false.
3. `POST /connections/{name}/remount` -> cleanup + mount.
4. `GET /connections` -> per-section status dict (mounted/desired/healthy/
   attempts/last_error) — consumed by the web UI.
5. `GET /health` -> JSON status + uptime; something external polls this
   every 30s, so it must never block on a dead mount.

## Periodic checker

Started on app startup (`asyncio.create_task`, loop every 5s):

- For each desired section: probe health in a worker thread with timeout.
- Healthy -> reset attempts counter.
- Dead/missing -> increment attempts, schedule recovery via
  `backoff_delay(attempts)`: base 30s, x2 per attempt, cap 300s, +/-25%
  jitter. For connection-level failures (`is_connection_error`) the delay is
  floored at 130s so a server-side "4 NEW conns/60 s" ban window expires,
  including the SYN retransmit tail of the failed attempt itself.
  Recovery = cleanup + mount; on success attempts reset to 0.

## Startup adoption

On startup the app scans config sections and:

- adopts a section whose mount point is already mounted and healthy
  (sets desired=true without remounting);
- mounts sections with `autostart=true`.

This makes service restarts non-disruptive for live mounts.

## Health probe semantics

`/proc/mounts` shows a FUSE mount as present even when the ssh backend is
dead — it lies. The only reliable check is a real directory read:
`probe_health` runs `os.scandir(mount_point)` in a thread with a timeout.
- success -> healthy;
- OSError ENOTCONN (107) / ESTALE (116) / ETIMEDOUT -> dead, recoverable;
- timeout -> treated as dead (thread is abandoned; it will die when the
  kernel eventually errors out).

## Cleanup semantics

`cleanup_mount(mount_point)`:
1. if in /proc/mounts: try `fusermount3 -u`, then lazy `-uz`, then umount;
2. kill any sshfs process whose argv contains the exact mount point
   (exact string equality — no prefix collisions);
3. wait briefly for the endpoint to disappear.

## Concurrency rules

- All blocking work (`subprocess`, `time.sleep`, scandir) runs via
  `asyncio.to_thread` or background tasks — never on the event loop.
- Per-section locks serialize mount/remount; the global config is read-only
  after startup (restart to pick up config changes).
