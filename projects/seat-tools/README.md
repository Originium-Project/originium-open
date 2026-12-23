# Seat tools

Four shell scripts that let several coding-agent sessions ("seats"), each in its own tmux session, pass messages and share one machine.

| Script | What it does |
|---|---|
| `inbox-wait.sh NAME [SECONDS]` | Run in the background by a seat. Returns when its inbox file `$SEAT_HOME/inbox/to-NAME.md` changes or after the time (default 600 s), and writes a heartbeat file while it waits. |
| `nudge.sh SESSION FILE` | Types the one line in `FILE` into a tmux session, but only when that pane shows an empty input prompt of a supported agent interface. A permission or choice dialog is never typed into, because Enter would answer it. |
| `timed-nudge.sh SESSION FILE [TRIES] [GAP]` | `nudge.sh` with retries for timers: waits out a busy pane, never types a second time after text is already in the box, and logs each outcome. Messages over 300 characters are refused. |
| `swarm-run.sh COMMAND...` | Runs a heavy command (tests, build, install) in one of a few slots, refuses when available memory is low, and starts it niced in a systemd user slice. |

## Settings

| Variable | Default | Used by |
|---|---|---|
| `SEAT_HOME` | `~/.local/state/seat-tools` | inbox, heartbeat and wake log |
| `SWARM_MIN_GB` | `4` | `swarm-run.sh` memory floor |
| `SWARM_SLOTS` | `4` | `swarm-run.sh` parallel commands |
| `SWARM_SLICE` | `swarm.slice` | `swarm-run.sh`; CPU and memory limits are whatever you set on this slice |
| `SWARM_SEAT` | `?` | name written to the `swarm-run.sh` log |
| `NUDGE_LOCK_DIR` | `${XDG_RUNTIME_DIR:-/tmp}/seat-tools-$UID` | lock folder of the nudge scripts; `swarm-run.sh` keeps its slots and log under it too |

## Requirements and limits

Bash 4+, tmux, `flock`; `swarm-run.sh` also needs `systemd-run --user` and `/proc/meminfo` (Linux).

`nudge.sh` reads the screen to decide whether a prompt is empty. It recognises the composer layouts of a few agent terminal interfaces as they looked when written; a new version of one can stop being recognised, and then nothing is typed. It works on tmux sessions of the same user on the same machine.

## Tests

Offline, with a fake `tmux`, and a temporary home:

```sh
python3 -B -m unittest discover -p 'test_*.py'
```
