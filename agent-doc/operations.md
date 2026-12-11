# Operations

## Service layout

- Unit: `sshfs-monitor.service` (installed to /etc/systemd/system by
  `scripts/apply-root-changes.sh`). Runs as **root**, binds 127.0.0.1:8000.
- Logs: `journalctl -u sshfs-monitor -f`.
- UI: http://127.0.0.1:8000/static/index.html
- Health: http://127.0.0.1:8000/health (polled externally every 30s).

## Deploy / update code

```bash
cd ~/projects/sshfs-monitor
/home/sv/.venv/bin/python3 -m unittest discover tests   # must pass
sudo bash scripts/apply-root-changes.sh                 # re-installs unit, restarts
journalctl -u sshfs-monitor -f                          # watch startup adoption
```

The unit has `Restart=always`, `RestartSec=3`, `KillSignal=SIGTERM`, so a
crash self-heals. Startup adoption means live mounts survive restarts
(healthy mounts are adopted, not remounted).

## Adding a host

1. Add a section to `sshfs_connections.conf` (see config.md).
2. `mkdir /mnt/<name>` if you want it owned by root now; otherwise the
   service creates it.
3. Restart the service, or use the API/UI to mount it.
4. Optional: regenerate aliases (`sshfsctl gen-aliases >> ~/.bashrc`).

## Backup / rollback

- Config backups: `sshfs_connections.conf.bak-*` (manual, keep them).
- `~/.ssh/config.bak-pre-fix-20261211`, `~/.bashrc.bak-20261211` exist.
- Code: branch `fix/monitor-recovery`; commit before deploying, tag a
  release when stable. Rollback = checkout old branch + restart service.

## Recovery runbook

### A mount is dead and not recovering

```bash
./bin/sshfsctl status <name>        # probe with timeout
journalctl -u sshfs-monitor | tail  # look for backoff messages
curl -s 127.0.0.1:8000/health      # per-section attempts/last_error
```

If attempts is climbing, backoff is working — wait (cap 300s). If the
service thinks it's healthy but users see errors, check the server side
(sshd limits, CrowdSec bans — see ssh-and-network.md).

### Whole service is down

```bash
systemctl status sshfs-monitor
sudo systemctl restart sshfs-monitor
```

### Stale SSH control sockets (hangs on first connect)

```bash
bash scripts/clean-stale-controls.sh     # removes sockets older than 2h
```

Caused by ControlMaster sockets whose master died without cleanup. The
monitor's own mounts are immune (`ControlPath=none`), but interactive ssh
uses `~/.ssh/cm/%C`.

### Transport endpoint is not connected

Classic dead FUSE mount. `mountlib.cleanup_mount` handles it on every
mount attempt; manually: `fusermount3 -uz /mnt/<name> && rmdir /mnt/<name>`.

## Security notes

- Service runs as root because mount points under /mnt are root-owned and
  mounts must be visible to all users (`allow_other`).
- API binds loopback only; do not expose :8000 without auth.
- `sshfs_connections.conf` stays out of git (gitignored).
- No passwords in unit files or shell history.

## Monitoring hooks

External poller hits `/health` every 30s — keep that endpoint fast and
non-blocking. It reports uptime + per-section state; wire it into any
alerting you have.
