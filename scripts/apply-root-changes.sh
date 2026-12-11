#!/usr/bin/env bash
# apply-root-changes.sh — root-level fixes for sshfs-monitor.
#
# Run as:  sudo bash /home/sv/projects/sshfs-monitor/scripts/apply-root-changes.sh
#
# What it does (idempotent, backs up everything first):
#   1. Fixes /root/.ssh/config:
#        - ServerAliveCountMax 1024 -> 4   (dead TCP hung for ~17h otherwise)
#        - adds ConnectTimeout 10 if missing
#        - fixes "Host 62.84.126.53:" -> "Host 62.84.126.53" (trailing colon
#          makes the pattern never match)
#   2. Installs scripts/sshfs-monitor.service (SIGTERM stop, correct PATH,
#      RestartSec=3), daemon-reload, restart, verifies /health.
#   3. Removes stale SSH control sockets older than 2h from
#      /root/.ssh/cm and /home/sv/.ssh/cm.
#   4. Ensures user_allow_other is present in /etc/fuse.conf.
set -euo pipefail

PROJ=/home/sv/projects/sshfs-monitor
TS=$(date +%Y%m%d-%H%M%S)
log() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*"; }

if [[ $EUID -ne 0 ]]; then
    echo "Run me as root: sudo bash $0" >&2
    exit 1
fi

# ---------------------------------------------------------------- 1. root ssh config
ROOT_SSH=/root/.ssh/config
if [[ -f "$ROOT_SSH" ]]; then
    cp -a "$ROOT_SSH" "$ROOT_SSH.bak-$TS"
    log "backup: $ROOT_SSH.bak-$TS"

    # ServerAliveCountMax 1024 -> 4 (only the global one, not per-host overrides)
    if grep -qE '^\s*ServerAliveCountMax\s+1024' "$ROOT_SSH"; then
        sed -i -E 's/^(\s*)ServerAliveCountMax\s+1024\b/\1ServerAliveCountMax 4/' "$ROOT_SSH"
        log "root ssh: ServerAliveCountMax 1024 -> 4"
    else
        warn "root ssh: global ServerAliveCountMax 1024 not found (already fixed?)"
    fi

    # ConnectTimeout 10 if missing entirely
    if ! grep -qE '^\s*ConnectTimeout' "$ROOT_SSH"; then
        sed -i '1i ConnectTimeout 10' "$ROOT_SSH"
        log "root ssh: added global ConnectTimeout 10"
    fi

    # "Host 62.84.126.53:" -> "Host 62.84.126.53"
    if grep -qE '^Host\s+62\.84\.126\.53:' "$ROOT_SSH"; then
        sed -i -E 's/^(Host\s+62\.84\.126\.53):.*$/\1/' "$ROOT_SSH"
        log "root ssh: fixed trailing colon in Host 62.84.126.53"
    fi
else
    warn "no $ROOT_SSH, skipping ssh config fixes"
fi

# ---------------------------------------------------------------- 2. systemd unit
UNIT_SRC="$PROJ/scripts/sshfs-monitor.service"
UNIT_DST=/etc/systemd/system/sshfs-monitor.service
if [[ -f "$UNIT_SRC" ]]; then
    if [[ -f "$UNIT_DST" ]]; then
        cp -a "$UNIT_DST" "$UNIT_DST.bak-$TS"
        log "backup: $UNIT_DST.bak-$TS"
    fi
    install -m 0644 "$UNIT_SRC" "$UNIT_DST"
    log "installed $UNIT_DST"
    systemctl daemon-reload
    systemctl restart sshfs-monitor.service
    sleep 2
    if systemctl is-active --quiet sshfs-monitor.service; then
        log "sshfs-monitor.service is active"
    else
        warn "service failed to start; last logs:"
        journalctl -u sshfs-monitor.service -n 30 --no-pager || true
        exit 1
    fi
else
    warn "missing $UNIT_SRC, skipping unit install"
fi

# ---------------------------------------------------------------- 3. stale control sockets
for d in /root/.ssh/cm /home/sv/.ssh/cm; do
    if [[ -d "$d" ]]; then
        n=$(find "$d" -type s -mmin +120 2>/dev/null | wc -l)
        if [[ "$n" -gt 0 ]]; then
            find "$d" -type s -mmin +120 -delete 2>/dev/null || true
            log "removed $n stale control socket(s) from $d"
        else
            log "no stale control sockets in $d"
        fi
    fi
done

# ---------------------------------------------------------------- 4. fuse.conf
if grep -qE '^\s*user_allow_other' /etc/fuse.conf; then
    log "/etc/fuse.conf: user_allow_other present"
else
    cp -a /etc/fuse.conf "/etc/fuse.conf.bak-$TS"
    echo user_allow_other >> /etc/fuse.conf
    log "/etc/fuse.conf: added user_allow_other"
fi

# ---------------------------------------------------------------- verify
log "verifying app imports..."
if sudo -u sv env PYTHONPYCACHEPREFIX=/tmp/opencode/pycache \
        /home/sv/.venv/bin/python3 -m py_compile "$PROJ/app.py" "$PROJ/mountlib.py"; then
    log "py_compile OK"
else
    warn "py_compile failed — service may be running old code"
fi

sleep 1
if command -v curl >/dev/null; then
    log "GET /health:"
    curl -fsS http://127.0.0.1:8000/health | head -c 2000 || warn "/health not reachable yet"
    echo
fi

log "done. Check: systemctl status sshfs-monitor.service; journalctl -u sshfs-monitor.service -f"
