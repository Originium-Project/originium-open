# Failure table: the broker opens the SQLite store

Edited for publication: session and person names, job and commit ids and source line numbers are removed. File, function and test names refer to a private tree that is not part of this repository.

Three reviews by another model family read this page before the code was written. At the time of writing nothing here was live: `routerSwitches.store` stays unset until the activation command exists.

## Promises

- **B1.** The ledger is chosen at broker start, by what is on disk, and never changes while the broker runs. Never a second ledger beside a database.
- **B2.** The switches decide whether new work may start, never which ledger is read. Unfinished work in either ledger keeps the old path closed.
- **B3.** New store work needs a ready store that the settings name. Every refusal has its own code, and `broker status` shows the same reason.
- **B4.** A start that could not use the store is never final: it is tried again when the settings are read again, without a restart.
- **B5.** An older release never works past an activated store: `store: "sqlite"` is valid only with settings version 2, which every older release refuses.

## Choice at start

| `store` | Database or its record on disk | Broker |
|---|---|---|
| absent or `file` | no | `attempts.json`, as before |
| `sqlite` | no | `not-initialised`: old path open with switches OFF, ON refused |
| `sqlite` | yes | SQLite |
| absent, `file`, anything else | yes | SQLite is read and fences; new work refused, `ATTEMPTS_STORE_MISMATCH` |
| settings unreadable | yes | SQLite for recovery only; new work waits for readable settings that agree with the disk |

## Steps

Tests `W…` are in `tests/p3-store-binding.test.mjs`, `RT-…` in `tests/p3-start-recovery.test.mjs`. `W8` was not yet written.

| Step | Kill or restart | Settings unreadable | Switch flips | Disk full or folder refused |
|---|---|---|---|---|
| **A1** Read the setting | Read again at the next start. **W1** | Bound by the disk, new work refused, recovers after the repair. **W2** | No effect on the choice. **W3** | Nothing is written |
| **A2** Open the store | No write before the check. **W1** | As A1; both repairs in either order. **RT-39** | As A1 | Refused with the store's reason; the next good write clears it. **W4** |
| **A3** OFF at start with unfinished work | Old path stays closed through restarts. **W5** | As A1 | ON resumes only if ready. **W3** | Stays closed |
| **A4** Setting changed or removed while running | The next start decides; the disk still fences. **W6**, **W7** | As A1 | As A3 | Not affected |
| **A4b** A database appears beside a running broker | New work and old-path work are refused until a restart, with the switches ON and OFF; after it unfinished work fences. **W7** | As A1 | Refused either way. **W7** | Not affected |
| **A5** Database lost or never made | Lost: closed until a restart finds it. Never made: `not-initialised`. **W10** | As A1 | As A3 | As A2 |
| **A6** Stop | The broker's own store answers until it is closed, so a drain writes its stop proof. `an ordinary drain on a store the broker opened by itself` | No proof | As A3 | No proof |
| **A7** An older release is installed over the store | No launch, no `attempts.json`, SQLite unchanged; three releases, one of them from before the store key, and one with an unfinished attempt. **W8, not yet written** | – | With ON, the worse case | Not tested |
| **A8** `broker evidence` reads | Never starts a broker, changes nothing. **W9** | Still answers. **W9** | Still answers. **W9** | `STORE_UNAVAILABLE` with a reason. **W9** |

## Known limits

- A database lost under a running broker keeps new work and the old path closed until a restart, on purpose.
- A settings file that is missing at start (not damaged) means the defaults. After it is back the broker asks for one restart.
- A refusal for invalid settings carries only the code `ATTEMPTS_SWITCH_INCOMPATIBLE`; the text comes from loading the settings.
- Not in this piece: the identity check of the database, permit and settlement in the store, evidence rows and the log copy, activation. Four tests are marked `todo` and name the piece that removes the mark.
