# Config schema

Config file: `sshfs_connections.conf` (INI), path overridable via env var
`SSHFS_MONITOR_CONF`. One section per remote host:

```ini
[stg_w02]
mount_point=/mnt/stg_w02
remote_user=naumov
remote_host=185.76.252.13
remote_port=7725
remote_path=/
options=cache=yes
autostart=true
```

## Keys

| Key | Required | Default | Meaning |
|---|---|---|---|
| `mount_point` | yes | — | local dir to mount at (created if missing) |
| `remote_user` | yes | — | SSH user |
| `remote_host` | yes | — | hostname or IP |
| `remote_port` | no | `22` | SSH port |
| `remote_path` | no | `/` | remote path, may be empty for `host:` form |
| `options` | no | `` | extra `-o` options, comma-separated |
| `autostart` | no | `false` | mount at service startup; also marks desired |

Notes:

- Section name = connection name used in URLs and CLI (`stg_w02`).
- File is gitignored on purpose (contains hostnames/usernames).
- Prefer key auth. If a password must be embedded (e.g. `bf_siyanie`),
  keep the file out of git and never echo it into logs/history.

## Canonical options (added by mountlib, do not duplicate)

`build_mount_command` always appends these after user `options`:

| Option | Why |
|---|---|
| `reconnect` | sshfs reconnects after network drop |
| `ServerAliveInterval=15` | SSH-level keepalive every 15s |
| `ServerAliveCountMax=4` | dead peer detected in ~60s, not ~hours |
| `ConnectTimeout=10` | fail fast instead of hanging forever |
| `TCPKeepAlive=yes` | kernel-level keepalive |
| `allow_other` | other users/processes can read the mount (needs `user_allow_other` in /etc/fuse.conf) |
| `follow_symlinks`, `transform_symlinks` | remote symlinks resolve locally |
| `StrictHostKeyChecking=no` | unattended mounts never block on host key prompts |
| `ControlMaster=no`, `ControlPath=none` | mounts must NOT ride a multiplexed master socket; a dead master must not take the mount down (AGENTS.md invariant 5) |

## Legacy aliases (~/.bashrc)

The old hand-written `*_mount` aliases bypassed all of this. The generated
block appended to `~/.bashrc` replaces them:

```bash
sshfsctl gen-aliases >> ~/.bashrc   # after adding sections
```

Generated wrappers (`<name>_mount`, `<name>_umount`, `<name>_status`,
`<name>_remount`) call `bin/sshfsctl`, which reads the same INI file.
Later bash definitions win, so generated aliases override old broken ones.

Known legacy problems fixed by this: missing `reconnect` on most aliases,
missing ServerAlive*, `-P 24242` instead of `-p` (ekohim), stray space in
`cms1` remote spec, duplicate base9/pechkin definitions.

## /etc/fuse.conf

Needs `user_allow_other` for non-root mounts with `allow_other`.
The root service runs as root so it works regardless; the script
`scripts/apply-root-changes.sh` ensures it is present.
