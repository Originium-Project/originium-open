# Graded exam

The grading half of an exam for coding models: a task format, hidden tests run in a sandbox, and a score between 0 and 1 in place of pass or fail. It does not call any model. Produce a patch however you like, then grade it.

```sh
node grade.mjs tasks/add-clamp my-answer.patch
# {"task":"add-clamp","score":1,"f2pPass":3,"f2pTot":3,"p2pPass":2,"p2pTot":2}
```

Without a patch argument it grades the untouched workspace.

## The score

The hidden tests are split by running them once on the untouched workspace and once with the reference patch:

- **fail-to-pass** (`f2p`): tests that fail on the untouched workspace. They measure what was asked for.
- **pass-to-pass** (`p2p`): tests that already pass. They measure what must keep working.

`score = (f2p passed / f2p total) × (p2p passed / p2p total)`

Breaking something that worked lowers the score in proportion and does not erase it. A patch that does not apply scores 0. When grading itself cannot run (no sandbox, broken task, a reference that does not pass everything) the score is `null`, never 0. When the untouched workspace cannot even load its tests, every test the reference passes counts as fail-to-pass.

## Task format

```
TASK_ID/
  task.json               id, kind, mode, prompt, expectedOutput, acceptanceChecks, timeoutSeconds, grade
  workspace.tar           what the model starts from (plain files and folders only)
  hidden/run.json         ["node","--test",...] or ["python3","-B","-m","unittest",...]
  hidden/overlay/         the hidden test files, mounted read-only over the workspace
  hidden/reference.patch  a known-good answer
```

A `review` task has `hidden/reference.json`, a list of the planted findings, instead of tests. **No review scorer is included**: the grading of review answers was never written as a standalone program.

Two synthetic tasks are under `tasks/`: a code task (`add-clamp`) and a review task (`review-off-by-one`).

Before a task counts, check that the reference scores 1, the untouched workspace scores below 1, a second correct answer written differently also scores 1, and every hidden assertion follows from a sentence in the prompt.

## Sandbox and limits

Candidate code runs only inside Bubblewrap: no network, a private process space, a cleared environment, and only the workspace writable. The hidden test files are readable to the code under test, because the tests run it in the same process. It is containment for grading, not a defence against a determined attacker.

Only top-level tests are counted for Node, and each must have a distinct name. Requires Linux, `/usr/bin/bwrap` with user namespaces, Node.js 24, Git, and Python 3 for Python tasks.

## Tests

```sh
node --test tests/grade.test.mjs
```

The end-to-end tests skip where Bubblewrap cannot create namespaces.
