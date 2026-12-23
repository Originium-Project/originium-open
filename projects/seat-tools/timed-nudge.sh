#!/usr/bin/env bash
# timed-nudge.sh SESSION MESSAGE-FILE [TRIES] [GAP-SECONDS]: nudge.sh with retries, for systemd timers.
# nudge.sh types nothing when the pane is busy or shows a dialog (exit 3 or 6); a one-shot timer then loses the wake.
# This retries until nudge.sh says "sent" (exit 0) or TRIES is used up, and writes one line per outcome to the wakes log.
# Serializes the full paste+Enter+verify cycle under flock on $NUDGE_LOCK_DIR/nudge-<session>.lock (default
# ${XDG_RUNTIME_DIR:-/tmp}/seat-tools-$UID; released while sleeping between tries so other senders are not starved),
# and exits 2 loudly to stderr on a stuck paste (nudge.sh rc=8, after 2 Enter retries; NOT re-typed to avoid doubling).
# Files: $SEAT_HOME/wakes/log (SEAT_HOME defaults to $HOME/.local/state/seat-tools); nudge.sh is found beside this script.
set -u
SEAT_HOME=${SEAT_HOME:-$HOME/.local/state/seat-tools}
s=${1:?session}; f=${2:?message file}; n=${3:-12}; gap=${4:-45}; i=0
[[ "$s" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "URGENT NUDGE BAD INPUT: bad session name '$s'" >&2; exit 2; }
if [ ! -f "$f" ] || [ ! -r "$f" ] || ! input=$(tr -d '\n' < "$f"); then
  echo "URGENT NUDGE BAD INPUT: cannot read message file $f" >&2
  exit 2
fi
if [ "${#input}" -gt 300 ]; then
  echo "URGENT NUDGE REFUSED: $s message exceeds 300 characters (${#input})" >&2
  exit 2
fi
unset input
NUDGE_CMD=${NUDGE_CMD:-"$(dirname "$(readlink -f "$0")")/nudge.sh"}
LOG_FILE=${LOG_FILE:-"$SEAT_HOME/wakes/log"}
NUDGE_LOCK_DIR=${NUDGE_LOCK_DIR:-${XDG_RUNTIME_DIR:-/tmp}/seat-tools-$UID}
NUDGE_LOCK_WAIT_S=${NUDGE_LOCK_WAIT_S:-30}
LOCK="$NUDGE_LOCK_DIR/nudge-$s.lock"
mkdir -p "$(dirname "$LOG_FILE")"
mkdir -p -m 700 "$NUDGE_LOCK_DIR"
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
out=""; rc=6
while [ "$i" -lt "$n" ]; do
  i=$((i+1))
  exec 9>>"$LOCK" || { out="cannot open lock $LOCK"; rc=6; [ "$i" -lt "$n" ] && sleep "$gap"; continue; }
  if ! flock -w "$NUDGE_LOCK_WAIT_S" 9; then
    exec 9>&-
    out="lock timeout waiting for $LOCK"
    rc=6
    [ "$i" -lt "$n" ] && sleep "$gap"
    continue
  fi
  out=$(NUDGE_TIMED=1 NUDGE_LOCK_HELD="$s" NUDGE_LOCK_DIR="$NUDGE_LOCK_DIR" bash "$NUDGE_CMD" "$s" "$f" 2>&1); rc=$?
  flock -u 9
  exec 9>&-
  if [ "$rc" = 0 ]; then echo "$(date -u +%FT%TZ) $s sent try=$i $(basename "$f")" >> "$LOG_FILE"; exit 0; fi
  # 8 = typed but not submitted (even after 2 Enter retries): typing again would double the line -> stop and exit 2 loudly.
  if [ "$rc" = 8 ]; then
    msg="URGENT STUCK PASTE: $s $(basename "$f") typed but NOT submitted after try=$i (nudge rc=8, exiting 2; NOT retried to avoid doubling): ${out:0:200}"
    echo "$(date -u +%FT%TZ) $msg" >> "$LOG_FILE"
    printf '%s\n' "$msg" >&2
    exit 2
  fi
  if [ "$rc" = 2 ]; then
    msg="URGENT NUDGE BAD INPUT: $s $(basename "$f") (rc=2): ${out:0:200}"
    echo "$(date -u +%FT%TZ) $msg" >> "$LOG_FILE"
    printf '%s\n' "$msg" >&2
    exit 2
  fi
  case "$rc" in
    3|6) ;;
    *)
      msg="URGENT NUDGE NOT CONFIRMED: $s $(basename "$f") (rc=$rc, try=$i). Check the pane before resending. ${out:0:200}"
      echo "$(date -u +%FT%TZ) $msg" >> "$LOG_FILE"
      printf '%s
' "$msg" >&2
      exit 2
      ;;
  esac
  [ "$i" -lt "$n" ] && sleep "$gap"
done
msg="URGENT NUDGE FAILED: $s NOT SENT after $i tries (last rc=${rc:-?}: ${out:0:200}) $(basename "$f")"
echo "$(date -u +%FT%TZ) $msg" >> "$LOG_FILE"
printf '%s\n' "$msg" >&2
exit 1
