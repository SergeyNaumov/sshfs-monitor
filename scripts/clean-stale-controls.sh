#!/usr/bin/env bash
# clean-stale-controls.sh — remove dead SSH ControlMaster sockets.
# Safe to run from cron/systemd timer: a live multiplexed session recreates its
# socket on the next connection (ControlMaster auto), so removing old sockets
# only costs one reconnect.
#
# Usage: clean-stale-controls.sh [older-than-minutes]   (default 120)
set -euo pipefail

MIN_AGE="${1:-120}"
total=0
for d in /root/.ssh/cm /home/sv/.ssh/cm "$HOME/.ssh/cm"; do
    [[ -d "$d" ]] || continue
    n=$(find "$d" -type s -mmin +"$MIN_AGE" 2>/dev/null | wc -l)
    if [[ "$n" -gt 0 ]]; then
        find "$d" -type s -mmin +"$MIN_AGE" -delete 2>/dev/null || true
        echo "removed $n stale socket(s) from $d"
        total=$((total + n))
    fi
done
echo "cleaned $total stale control socket(s)"
