#!/usr/bin/env bash
# fix-root-ssh-multiplexing.sh — одну схему ControlMaster для ВСЕХ хостов в /root/.ssh/config.
#
# Зачем: без общего Host * каждый вызов ssh/rsync/sftp на голый IP идёт новым TCP.
# Сервера с анти-брутфорсом (4 новых соединения/60 с) банят IP, после чего падают
# и sshfs-маунты. Один сокет на (user, host, port) убирает пачки соединений.
#
# Usage: sudo bash scripts/fix-root-ssh-multiplexing.sh [--normalize]
#
#   --normalize  закомментировать per-host ControlMaster/ControlPath ДО добавленного
#                блока, чтобы везде использовался один путь %C (иначе первый
#                найденный ControlPath в файле побеждает и схемы остаются разными).
#
# Идемпотентен, делает бэкап, после правки печатает эффективный ssh -G.
# Переменная SSH_CFG позволяет прогнать скрипт на тестовом файле без root.
set -euo pipefail

CFG=${SSH_CFG:-/root/.ssh/config}
CM_DIR=${SSH_CM_DIR:-$(dirname "$CFG")/cm}
MARK="# ssh-monitor: global multiplexing"
TS=$(date +%Y%m%d-%H%M%S)
NORMALIZE=0
[[ ${1:-} == "--normalize" ]] && NORMALIZE=1

log() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*"; }

if [[ $CFG == /root/.ssh/config && $EUID -ne 0 ]]; then
    echo "Run as root: sudo bash $0" >&2
    exit 1
fi

install -d -m 700 "$(dirname "$CFG")" "$CM_DIR"
chmod 700 "$(dirname "$CFG")" "$CM_DIR"

if [[ -f $CFG ]]; then
    cp -a "$CFG" "$CFG.bak-$TS"
    log "backup: $CFG.bak-$TS"
else
    : > "$CFG"
    chmod 600 "$CFG"
    log "created $CFG"
fi

# гарантируем перевод строки в конце, иначе блок приклеится к последней опции
if [[ -s $CFG && $(tail -c1 "$CFG" | wc -l) -eq 0 ]]; then
    echo >> "$CFG"
fi

if grep -qF "$MARK" "$CFG"; then
    log "блок глобального мультиплексирования уже есть"
else
    cat >> "$CFG" <<EOF

$MARK
# Один TCP-сокет на (user, host, port); ControlPersist держит мастер 10 минут.
# Маунтам sshfs это не мешает: им передаётся -o ControlMaster=no -o ControlPath=none.
Host *
    ControlMaster auto
    ControlPath ~/.ssh/cm/%C
    ControlPersist 10m
EOF
    log "добавлен блок 'Host *' (ControlMaster auto, %C, 10m)"
fi

MARK_LINE=$(grep -nF "$MARK" "$CFG" | head -1 | cut -d: -f1)

# Per-host Control* до нашего блока переопределяют общий сокет (first match wins).
EARLY=$(awk -v stop="$MARK_LINE" '
    FNR < stop && /^[[:space:]]*(ControlMaster|ControlPath)[[:space:]]/ {print FNR": "$0}
' "$CFG")
if [[ -n $EARLY ]]; then
    if (( NORMALIZE )); then
        python3 - "$CFG" "$MARK_LINE" <<'PY'
import sys
path, stop = sys.argv[1], int(sys.argv[2])
lines = open(path, encoding="utf-8").read().splitlines(keepends=True)
changed = False
for i, line in enumerate(lines, 1):
    if i >= stop:
        break
    s = line.lstrip()
    if s.startswith(("ControlMaster", "ControlPath")):
        lines[i - 1] = "# disabled (global %C scheme): " + line
        changed = True
if changed:
    open(path, "w", encoding="utf-8").writelines(lines)
PY
        log "--normalize: per-host ControlMaster/ControlPath закомментированы"
    else
        warn "есть per-host Control* до общего блока — они переопределяют схему:"
        printf '  %s\n' "$EARLY"
        warn "перезапусти с --normalize, чтобы свести всё к одному %C"
    fi
fi

log "оставшиеся Control* строки:"
grep -nE '^[[:space:]]*(ControlMaster|ControlPath|ControlPersist)' "$CFG" || true

log "проверка эффективного конфига (ssh -G, без подключения):"
for h in 185.76.253.217 web01.trade.su 185.76.252.12 github.com; do
    printf '  %-18s ' "$h"
    ssh -F "$CFG" -G "$h" 2>/dev/null | grep -E '^control(master|path) ' | tr '\n' ' ' || true
    echo
done

log "готово. Проверка мастера: ssh <host> true; ssh -O check <host>"
