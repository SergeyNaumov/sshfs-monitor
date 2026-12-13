# sshfs-monitor — agent guide

FastAPI service that mounts remote hosts over SSHFS and keeps them healthy.
Config: `sshfs_connections.conf`. UI: `http://127.0.0.1:8000/static/index.html`.
Runs as root via systemd (`sshfs-monitor.service`).

## Quick start (dev)

```bash
cd ~/projects/sshfs-monitor
python3 -m unittest discover tests        # unit tests, no mounts needed
SSHFS_MONITOR_CONF=./sshfs_connections.conf \
  /home/sv/.venv/bin/python3 -m uvicorn app:app --port 8001   # run locally
./bin/sshfsctl list                      # CLI: same config file
```

## Repo map

| Path | Purpose |
|---|---|
| `app.py` | FastAPI service: async mount manager, backoff, health API |
| `mountlib.py` | Shared logic: config parsing, command builder, health probe, cleanup |
| `bin/sshfsctl` | CLI: list/status/mount/umount/remount/doctor/gen-aliases |
| `sshfs_connections.conf` | INI config, one section per host (gitignored) |
| `static/` | Minimal web UI |
| `scripts/apply-root-changes.sh` | Root fixes: /root/.ssh/config, systemd unit |
| `scripts/fix-root-ssh-multiplexing.sh` | Root: one `ControlMaster auto` + `%C` scheme for all hosts |
| `scripts/clean-stale-controls.sh` | Remove dead SSH control sockets |
| `tests/test_mountlib.py` | unittest suite (no root, no network) |

## Runtime invariants

1. **One mount path.** All mounts use `mountlib.build_mount_command`.
   Never hand-write sshfs option strings elsewhere.
2. **Desired-state monitoring.** A section is auto-recovered only while
   `desired` (mounted via API, `autostart=true`, or adopted at startup).
   Explicit umount sets `desired=false` and stops recovery.
3. **Health = real readdir.** `/proc/mounts` alone lies about dead FUSE
   mounts; `mountlib.probe_health` does scandir in a thread with timeout.
4. **Backoff, never tight-loop.** Recovery delays: 30s base, x2 per attempt,
   cap 300s, jitter +/-25%. Connection-level errors (reset/timeout/refused)
   get a floor of 130s: servers with a "4 NEW conns/60 s" anti-bruteforce rule
   DROP the client IP, and one failed connect already burns 4 SYN retransmits,
   so a faster retry would only refresh that ban. Reset on success.
5. **No multiplexing for mounts.** Mount commands pass
   `ControlMaster=no ControlPath=none`: a dead master socket must not be
   able to kill an sshfs mount.
6. **Exact process matching.** `find_sshfs_pids` compares argv entries by
   equality, so `/mnt/stg_w02` never matches `/mnt/stg_w02_old`.
7. **No secrets in config or shell history.** Use key auth; if a password
   must be embedded, flag it in docs and keep the file out of git.

## Documentation index

- [Architecture](./agent-doc/architecture.md) — request flow, state machine, endpoints
- [Config schema](./agent-doc/config.md) — INI keys, option cheat-sheet, aliases
- [Operations](./agent-doc/operations.md) — systemd, deploy, backup, recovery runbook
- [Troubleshooting](./agent-doc/troubleshooting.md) — symptom -> cause -> fix table
- [SSH and network](./agent-doc/ssh-and-network.md) — keepalive, ControlMaster, server limits
- [Development](./agent-doc/development.md) — code map, tests, adding hosts

## Known pitfalls (read before changing app.py)

- `os.stat`/`os.path.isdir` on a dead FUSE mount blocks forever -> always
  probe via `mountlib.probe_health` (thread + timeout), never inline.
- Blocking calls (`subprocess.run`, `time.sleep`) must stay off the event
  loop: wrap in `asyncio.to_thread`.
- The service runs as root; mount commands do NOT use sudo. If you run
  `sshfsctl mount` manually as a normal user, /mnt may refuse (use --sudo).
- `sshfs_connections.conf` is gitignored on purpose (contains hosts/users).
