import { readdir, stat } from 'node:fs/promises';
import { join, resolve, basename } from 'node:path';
import { json } from './io.mjs';

export const safeId = s => typeof s === 'string' && /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,120}$/.test(s);

// Validate task.json in `dir`. Code tasks grade with hidden tests; review tasks with a hidden reference.
export async function loadTask(dir) {
  dir = resolve(dir);
  const t = await json(join(dir, 'task.json'));
  if (!safeId(t.id) || t.id !== basename(dir) || !['code', 'review'].includes(t.kind) || typeof t.prompt !== 'string' || !t.prompt.trim() ||
      !['read', 'write'].includes(t.mode) || (t.kind === 'review' && t.mode !== 'read') ||
      !Number.isInteger(t.timeoutSeconds) || t.timeoutSeconds < 1 || t.timeoutSeconds > 3600 ||
      t.expectedOutput === undefined || t.acceptanceChecks === undefined) throw new Error(`Invalid task contract: ${basename(dir)}`);
  if (t.kind === 'code' ? t.grade?.type !== 'tests' || t.grade.run !== 'hidden/run.json' || t.grade.reference !== 'hidden/reference.patch'
    : t.grade?.type !== 'judge' || t.grade.reference !== 'hidden/reference.json') throw new Error(`Invalid grading contract: ${t.id}`);
  await stat(join(dir, 'workspace.tar'));
  await stat(join(dir, t.grade.reference));
  if (t.kind === 'code') { await stat(join(dir, t.grade.run)); await stat(join(dir, 'hidden/overlay')); }
  return { ...t, dir };
}

export async function loadTasks(base) {
  const tasks = [], ids = new Set();
  let entries;
  try { entries = await readdir(base, { withFileTypes: true }); } catch (e) { if (e.code === 'ENOENT') return tasks; throw e; }
  for (const entry of entries.sort((a, b) => a.name.localeCompare(b.name))) {
    if (!entry.isDirectory()) continue;
    const task = await loadTask(join(base, entry.name));
    if (ids.has(task.id)) throw new Error(`Duplicate task id: ${task.id}`);
    ids.add(task.id); tasks.push(task);
  }
  return tasks;
}
