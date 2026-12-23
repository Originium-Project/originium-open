# Merge gate

A read-only Python script that decides whether the agent that wrote a pull request may merge it, needs someone else to merge it, or may not merge it at all. It prints one line per check and a `RESULT` line. It never merges, pushes or comments.

```sh
python3 -I -B merge-check.py --repo OWNER/NAME --pr NUMBER --sha HEAD_SHA --role lead \
  [--review REVIEW_ID ...] [--writer-family FAMILY ...]
```

| Result | Exit | Meaning |
|---|---|---|
| `RESULT SELF-MERGE` | 0 | All checks passed; the line prints the `gh pr merge --match-head-commit` command for exactly this head. |
| `RESULT PARENT` | 2 | Nothing failed, but this repository or these paths need a second person or agent to merge. |
| `RESULT FAIL` | 1 | At least one check failed. Anything it cannot verify fails. |
| `RESULT FAIL usage` | 3 | Bad arguments. |

## What each check is for

| Check | Passes when | What it prevents |
|---|---|---|
| `l` | Only while a freeze file exists: the body declares exactly one allowed `Freeze class:`. | Feature work merging during a freeze. |
| `a` | The pull request is open, clean, in the same repository, targets the default branch (or a `track2/` branch with a `Track 2` body line) and its head is the given SHA. | Merging something other than what was tested. |
| `b` | The branch is up to date, or a few commits behind a green main whose changes share no file and no build or test infrastructure with it. | Two changes that pass alone and break together. |
| `c` | Every commit is authored with a role address (`@users.noreply.local`). | Personal addresses in history. |
| `d` | Every check run on the head finished successfully (or was skipped) and the commit status is not failing. One configured repository also needs a local test receipt for the exact head. | Merging on a red or half-run CI. |
| `e` | The repository is private and the changed paths are ones the author may merge alone; a public repository, a restricted name or code in another private repository gives `PARENT`. | An agent widening its own authority. |
| `f` | Always passes; it lists changed paths that match the sensitive-word list (credentials, permissions, deploy, billing and the like) and hands them to `g`. | Sensitive files slipping through as small changes. |
| `g` | A risky change (sensitive or core paths, or more than 300 changed lines outside tests and UI) names a review by a different model family that finished and covers this head. | Unreviewed risky code, and a model reviewing its own family's work. |
| `h` | The main branch's own run at its current head is green, or this pull request is declared the fix for that red run. | Building on a broken main. |
| `i` | Configured repositories only: a recorded local check run for the exact head verifies. | CI that does not run the real suite. |
| `j` | The body has exactly one `Written by:` line that checks out: router job ids found in the event log, an external lane in the ledger, or a listed exception that fits the changed files. | Claims of delegation or review nobody can verify. |
| `k` | Required body lines are present: the ticket it is part of, the track, a root cause for a fix, what already exists for a new file, and a [failure table](../failure-tables/README.md) for a large change to stateful code. | Fixes without a cause, rebuilding what exists, state changes without a failure analysis. |

## What you must adapt

The script is configured by constants at the top and near each check: the repository names (`example-org/...`), the sensitive and risky word lists, the line thresholds, the required CI job names and the file locations under `~/.local/state/merge-gate` and `~/.config/merge-gate`. These are one team's rules, shown as they are used, not a general policy engine.

Checks `g` and `j` read event logs written by a job router that is not part of this repository. Without those logs a risky change and a router claim both fail, on purpose. `i` calls a `run-checks.py` tool from an installed release directory, also not included.

It trusts what the GitHub API returns, and its `Written by` and red-main-fix claims are partly the author's own word; the output says which. It guards against mistakes by cooperating agents, not against a hostile one.

## Requirements and tests

Linux, Python 3.10 or newer, an authenticated `gh` CLI. The tests are offline, with a fake GitHub API:

```sh
python3 -B -m unittest discover -p 'test_*.py'
```
