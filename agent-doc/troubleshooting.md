# Troubleshooting

## Symptom -> cause -> fix

| Symptom | Cause | Fix |
|---|---|---|
| Mount dies, never comes back | old code: UI mounts not registered in ACTIVE_MOUNTS; conf without `reconnect` | fixed by new app.py (desired-state monitoring); ensure section exists in conf and is mounted via API/UI |
| Mount hangs for hours after network drop | `ServerAliveCountMax 1024` in /root/.ssh/config | `sudo bash scripts/apply-root-changes.sh` rewrites it to 4 |
| `Transport endpoint is not connected` | dead FUSE mount left behind | service auto-cleans on next attempt; manual: `fusermount3 -uz /mnt/<name>` |
| First ssh connect hangs ~seconds then works | stale ControlMaster socket | `bash scripts/clean-stale-controls.sh`; sockets now under `~/.ssh/cm/%C` |
| sshfs mount fails: bad mount point | mount dir missing | service creates it (`ensure_mount_dir`); CLI does too |
| Mount OK in /proc/mounts but `ls` hangs | FUSE backend dead, /proc lies | trust `probe_health`/`sshfsctl status`, not /proc/mounts |
| Repeated connect attempts get banned | server-side CrowdSec / PerSourcePenalties / `iptables recent` (4 NEW conns/60 s) | since 2026-12: base backoff 30s and 130s floor after reset/timeout (one failed connect alone burns 4 SYN retransmits), so the ban window expires; check `ipset`/`xt_recent` and allowlist the IP if it keeps happening |
| `allow_other` mount fails as normal user | no `user_allow_other` in /etc/fuse.conf | root script ensures it; or mount as root |
| ekohim_mount fails | legacy alias used `-P 24242` (scp flag) instead of `-p` | use generated `ekohim_mount` wrapper (sshfsctl) |
| cms1 alias broken | stray space in remote spec (`host :/`) | fixed in ~/.bashrc; prefer sshfsctl wrapper |
| Service restart kills mounts? | no — adoption | healthy mounts are adopted at startup, not remounted |
| /health 404 | old app.py running | run root script to reinstall+restart unit |

## Diagnostics cheat-sheet

```bash
# what does the service think?
curl -s 127.0.0.1:8000/health | python3 -m json.tool

# per-section probe (real readdir, with timeout)
./bin/sshfsctl status <name>

# everything at once
./bin/sshfsctl doctor

# raw view of mounts
grep sshfs /proc/mounts

# which sshfs processes exist for a mount point?
python3 -c "import mountlib; print(mountlib.find_sshfs_pids('/mnt/<name>'))"

# service logs
journalctl -u sshfs-monitor --since "-10 min"
```

## Why not just use /proc/mounts?

A FUSE mount whose userspace daemon died stays listed in /proc/mounts
until something touches it; touching it can block forever (uninterruptible
scandir on a dead fuse connection). That is why every health check in this
project goes through `mountlib.probe_health` (thread + timeout) and never
inline stat/scandir.

## Why mounts don't use ControlMaster

If sshfs rode a multiplexed master socket, killing/restarting the master
would drop every mount sharing it, and a half-dead master produces weird
failures. Mounts therefore pass `ControlMaster=no ControlPath=none` and
each owns its own TCP connection with keepalives. Interactive ssh keeps
multiplexing (`~/.ssh/cm/%C`) — that's fine for shells.

## Backoff behaviour (expected, not a bug)

After repeated failures the retry delay grows: 5s -> 10s -> 20s ... up to
300s (+/-25% jitter). `attempts` in /health shows the current level. A
successful mount resets it to 0. If a host is permanently down, expect
one attempt per ~5 minutes forever — that's by design (desired-state).

## When to suspect the remote server

- Many hosts drop at once -> local network/VPN issue.
- One host drops on schedule -> server-side restart/cron/logrotate.
- Bans after rapid retries -> CrowdSec/fail2ban on target; check its logs,
  add the client IP to allowlist there.
