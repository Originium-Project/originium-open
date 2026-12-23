#!/usr/bin/env bash
# inbox-wait.sh NAME [MAX_SECONDS]
# Run in the background after every turn. Returns when the inbox file $SEAT_HOME/inbox/to-NAME.md changes, or after
# MAX_SECONDS (default 600). Each pass writes a heartbeat to $SEAT_HOME/heartbeat/NAME, so one look at that folder
# shows which sessions are alive. SEAT_HOME defaults to $HOME/.local/state/seat-tools. Exits 2 if there is no inbox.
set -u
L=${1:?name}; MAX=${2:-600}
SEAT_HOME=${SEAT_HOME:-$HOME/.local/state/seat-tools}
F=$SEAT_HOME/inbox/to-$L.md
[ -e "$F" ] || { echo "no inbox $F" >&2; exit 2; }
mkdir -p "$SEAT_HOME/heartbeat"
m0=$(stat -c %Y "$F"); t0=$(date +%s)
while :; do
  date -u +%FT%TZ > "$SEAT_HOME/heartbeat/$L"
  m=$(stat -c %Y "$F")
  if [ "$m" != "$m0" ]; then echo "INBOX CHANGED $(date -u +%FT%TZ): read the newest blocks in $F"; exit 0; fi
  [ $(( $(date +%s) - t0 )) -ge "$MAX" ] && { echo "no change in ${MAX}s: check your own work, then start me again"; exit 0; }
  sleep "${INBOX_POLL_S:-20}"
done
