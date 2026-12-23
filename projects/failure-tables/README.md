# Failure tables

A one-page check done before writing code that keeps state: list each step of the change, and for each way the step can be interrupted say what must still be true and which test shows it. Markdown only; there is nothing to install.

## When to write one

Before code for a risky change. The rule used here: more than 150 non-test lines in code that keeps state, such as a job broker, a router core, a store, a ledger, admission control, quota, billing or a release installer.

## What the page holds

One table. Rows are the steps of the change, in order. Columns are the interruptions:

- the process is killed at that step;
- the service restarts;
- reloading the settings fails;
- a feature switch flips;
- the disk fills.

Each cell states what must hold, not what the code does, and names the test that shows it. "No effect" and "nothing is written" are answers; an empty cell is a question nobody has asked yet. Add a column when a change has its own hazard, and keep a list of known limits under the table so that an accepted loss is written down.

## Order of work

1. Write the page.
2. A model from a different family than the author reviews the page, not the code. It looks for missing steps, missing interruptions and cells that claim more than a test could show.
3. Write the missing tests first and see them fail.
4. Write the code.
5. The pull request names the page in a `Failure table: <path>` body line. The [merge gate](../merge-gate/README.md) refuses a large change to stateful code without that line.

A test on a setup built by the test itself is a regression test. Where the cell is about a real restart or a real installed release, say so and run it there.

## Examples

Both come from real changes to a private job broker. Session and person names, job and commit ids and line numbers are removed. The source file, function, setting and test names are kept as they were; none of that code is part of this repository.

- [A finished review keeps the evidence it owes](examples/evidence-after-a-kill.md): a kill between saving an outcome and writing its events lost the events. The table follows one outcome through commit, publish and acknowledge.
- [Which ledger does the broker read?](examples/ledger-choice-at-start.md): a start that must pick one of two stores and never create a second one.

## Limits

A table shows which cases were thought about. It does not prove that the tests are right or that the list of interruptions is complete.
