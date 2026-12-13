# sshfs-monitor

FastAPI service that mounts remote hosts over SSHFS and keeps them healthy:
real health probes (not just /proc/mounts), exponential-backoff auto
recovery, startup adoption of live mounts, web UI and CLI.

**Agent/contributor guide:** [AGENTS.md](./AGENTS.md) -> [agent-doc/](./agent-doc/)
(architecture, config, operations, troubleshooting, ssh-and-network, development).

## Install

```bash
cd ~/projects/sshfs-monitor
python3 -m venv .venv && .venv/bin/pip install fastapi uvicorn
# config: one INI section per host, see agent-doc/config.md
cp sshfs_connections.conf.example sshfs_connections.conf  # then edit
sudo bash scripts/apply-root-changes.sh   # installs systemd unit, fixes /root/.ssh/config
sudo bash scripts/fix-root-ssh-multiplexing.sh --normalize   # one ControlMaster scheme for all hosts
```

## Use

```bash
./bin/sshfsctl list            # all sections + state
./bin/sshfsctl status <name>   # probe one mount (real readdir)
./bin/sshfsctl mount <name>    # canonical options, no hand-written sshfs strings
./bin/sshfsctl doctor          # mounts, fuse.conf, stale control sockets
```

Web UI: http://127.0.0.1:8000/static/index.html — health API: `/health`.

## Config

`sshfs_connections.conf` (gitignored), one section per host:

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

Canonical keepalive/reconnect options are added automatically by
`mountlib.build_mount_command` — never hand-write sshfs option strings.

## Dev

```bash
python3 -m unittest discover tests                       # unit tests, no root/network
SSHFS_MONITOR_CONF=./sshfs_connections.conf \
  .venv/bin/python3 -m uvicorn app:app --port 8001       # run locally
```

See [agent-doc/development.md](./agent-doc/development.md) for gotchas.
