#!/usr/bin/env bash
# Temporary read-only observations, to stdout. No daemon/timer, no archive reads.
set -euo pipefail

DURATION="${1:-900}"
INTERVAL="${2:-10}"
UNIT="${3:-rar-stream-reuse.service}"
if [[ ! "$DURATION" =~ ^[0-9]{1,4}$ || ! "$INTERVAL" =~ ^[0-9]{1,2}$ ||
      ! "$UNIT" =~ ^[a-zA-Z0-9_.@-]+\.service$ ]]; then
    echo "Usage: $0 [duration seconds 1..3600] [interval seconds 5..60] [service unit]" >&2
    exit 2
fi
# Avoid octal interpretation by bash arithmetic (e.g. 08).
DURATION=$((10#$DURATION))
INTERVAL=$((10#$INTERVAL))
if (( DURATION < 1 || DURATION > 3600 || INTERVAL < 5 || INTERVAL > 60 )); then
    echo "Duration must be 1..3600 seconds; interval 5..60 seconds" >&2
    exit 2
fi
deadline=$((SECONDS + DURATION))
while :; do
    echo "=== $(date -Is) ==="
    cat /proc/loadavg
    grep -E '^(MemAvailable|SwapFree):' /proc/meminfo
    for resource in cpu memory io; do
        printf '%s pressure\n' "$resource"
        cat "/proc/pressure/$resource" 2>/dev/null || true
    done
    # Cgroup v2: native child CPU is included; io.stat may not account for NFS.
    props=$(timeout 5 systemctl show "$UNIT" --no-pager -p ActiveState -p SubState -p MainPID \
        -p ControlGroup -p CPUUsageNSec -p MemoryCurrent -p TasksCurrent -p Result 2>&1) || true
    printf '%s\n' "$props"
    group=$(printf '%s\n' "$props" | sed -n 's/^ControlGroup=//p')
    if [[ "$group" == /* && "$group" != / && "$group" != *..* ]]; then
        for counter in cpu.stat memory.current memory.events io.stat pids.current; do
            echo "--- $counter"
            cat "/sys/fs/cgroup$group/$counter" 2>/dev/null || true
        done
    fi
    if command -v nfsstat >/dev/null; then timeout 5 nfsstat -c || true; fi
    echo
    if (( SECONDS >= deadline )); then break; fi
    remaining=$((deadline - SECONDS))
    sleep "$(( remaining < INTERVAL ? remaining : INTERVAL ))"
done
