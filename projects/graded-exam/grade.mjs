#!/usr/bin/env node
// Usage: node grade.mjs TASK_DIR [CANDIDATE.patch]
// Prints {task, score, f2pPass, f2pTot, p2pPass, p2pTot}. score is null when grading could not run
// (sandbox or setup failure); the reason goes to stderr and the exit status is 1.
import { loadTask } from './lib/tasks.mjs';
import { gradeTask } from './lib/score.mjs';

const [dir, patch] = process.argv.slice(2);
if (!dir) { console.error('usage: node grade.mjs TASK_DIR [CANDIDATE.patch]'); process.exit(2); }
const task = await loadTask(dir);
if (task.kind !== 'code') { console.error('only code tasks are graded by tests'); process.exit(2); }
const { error, ...line } = await gradeTask(task, patch ?? null);
console.log(JSON.stringify(line));
if (error) console.error(error);
process.exit(line.score === null ? 1 : 0);
