#!/usr/bin/env bash
# swarm-run.sh CMD...
# Run every heavy command (test suite, build, dependency install, large checkout) through this.
# 1. At most SWARM_SLOTS (default 4) such commands at once on the machine (flock slots under the lock folder): a
#    simple limit on parallel disk I/O that needs no root.
# 2. Refuses to start under SWARM_MIN_GB (default 4) GB available memory (exit 75).
# 3. Runs the command under nice 15 in a systemd user scope in SWARM_SLICE (default swarm.slice). This script sets no
#    CPU or memory limits itself: limits are whatever the user configures on that systemd slice.
# Lock folder: ${XDG_RUNTIME_DIR:-/tmp}/seat-tools-$UID (mode 0700). SWARM_SEAT, if set, is recorded in the log.
set -u
[ $# -ge 1 ] || { echo "usage: swarm-run.sh CMD..." >&2; exit 2; }
MIN=${SWARM_MIN_GB:-4}; SLOTS=${SWARM_SLOTS:-4}; SLICE=${SWARM_SLICE:-swarm.slice}
avail=$(awk '/MemAvailable/{print int($2/1048576)}' /proc/meminfo)
[ "$avail" -ge "$MIN" ] || { echo "swarm-run: only ${avail} GB available (need ${MIN}), not starting" >&2; exit 75; }
LOCKDIR=${NUDGE_LOCK_DIR:-${XDG_RUNTIME_DIR:-/tmp}/seat-tools-$UID}
mkdir -p -m 700 "$LOCKDIR" || exit 1
D=$LOCKDIR/swarm-slots
mkdir -p -m 700 "$D"
while :; do
  for ((i = 1; i <= SLOTS; i++)); do
    exec 9>"$D/slot$i"
    if flock -n 9; then
      t0=$(date +%s); systemd-run --user --scope --quiet --slice="$SLICE" --collect -- nice -n 15 "$@"; rc=$?
      echo "$(date -u +%FT%TZ) slot$i rc=$rc $(( $(date +%s)-t0 ))s ${SWARM_SEAT:-?} $(printf '%s ' "$@" | cut -c1-120)" >> "$D/log.tsv"
      exit $rc
    fi
    exec 9>&-
  done
  sleep 5
done
