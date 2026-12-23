import { mkdtemp, rm, readFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { tmpdir } from 'node:os';
import { command, git } from './io.mjs';
import { extractWorkspace } from './workspace.mjs';
import { runGrader } from './sandbox.mjs';

export function parseTestOutput(out, isPython) {
  const passed = new Set(), failed = new Set();
  if (isPython) {
    for (const line of out.split('\n')) {
      const m = line.match(/^(test_\S+\s+\([^)]+\))\s+\.\.\.\s+(ok|FAIL|ERROR|skipped.*)$/);
      if (m) {
        if (m[2] === 'ok' || m[2].startsWith('skipped')) passed.add(m[1]);
        else failed.add(m[1]);
      }
    }
  } else {
    // Node TAP top-level subtests: lines starting with "ok N - " or "not ok N - "
    for (const line of out.split('\n')) {
      const m = line.match(/^(ok|not ok)\s+\d+\s+-\s+(.+?)\s*$/);
      if (m) {
        if (m[1] === 'ok') passed.add(m[2]);
        else failed.add(m[2]);
      }
    }
  }
  return { passed, failed };
}

// res: { infra } | { applyFailed } | { passed, failed }. A sandbox or setup failure scores null, never 0.
// A patch that does not apply scores 0.
export function scoreFromSets(res, base) {
  const f2pTot = base.f2p.length, p2pTot = base.p2p.length;
  if (res.infra) return { score: null, f2pPass: null, f2pTot, p2pPass: null, p2pTot, f2pShare: null, p2pShare: null };
  if (res.applyFailed) return { score: 0, f2pPass: 0, f2pTot, p2pPass: 0, p2pTot, f2pShare: 0, p2pShare: 0 };
  const f2pPass = base.f2p.filter(name => res.passed.has(name)).length;
  const p2pPass = base.p2p.filter(name => res.passed.has(name)).length;
  const f2pShare = f2pTot > 0 ? f2pPass / f2pTot : 0;
  const p2pShare = p2pTot > 0 ? p2pPass / p2pTot : 1;
  return { score: f2pShare * p2pShare, f2pPass, f2pTot, p2pPass, p2pTot, f2pShare, p2pShare };
}

// Fail-to-pass: tests failing on the empty patch. Pass-to-pass: tests passing on it.
// Greenfield: the baseline fails at import/loader time (nothing passed, at most one failure) while the reference
// passes several tests; every test passing on the reference is then fail-to-pass and pass-to-pass is empty.
export function deriveBaseline(empty, ref) {
  const greenfield = empty.passed.size === 0 && empty.failed.size <= 1 && ref.passed.size > 1;
  const f2p = greenfield ? [...ref.passed].sort() : [...empty.failed].sort();
  const p2p = greenfield ? [] : [...empty.passed].sort();
  return { greenfield, f2p, p2p };
}

const infra = error => ({ infra: true, error });

// Extract the workspace, apply the patch (empty or null = none), and run the hidden tests inside the sandbox.
export async function runTaskTests(task, patchPath = null, { runner = runGrader, timeoutMs = 60000 } = {}) {
  let temp;
  try {
    temp = await mkdtemp(join(tmpdir(), 'grade-'));
    const work = join(temp, 'ws');
    await extractWorkspace(join(task.dir, 'workspace.tar'), work);
    if (patchPath && (await readFile(patchPath)).length > 0) {
      await git(work, ['init', '-q']);
      const applied = await command('git', ['apply', '--whitespace=nowarn', resolve(patchPath)], { cwd: work });
      await rm(join(work, '.git'), { recursive: true, force: true });
      if (applied.code !== 0) return { applyFailed: true };
    }
    const result = await runner(task, work, { timeoutMs });
    if (!result.entered) return infra('sandbox did not start');
    const text = result.stdout.toString() + '\n' + result.stderr.toString();
    return { applyFailed: false, timedOut: result.stopped, exitCode: result.code, ...parseTestOutput(text, result.isPython) };
  } catch (e) {
    return infra(e.message);
  } finally {
    if (temp) await rm(temp, { recursive: true, force: true });
  }
}

// Baseline from the empty patch and the reference patch. Returns { error } when it cannot be established.
export async function establishBaseline(task, options) {
  const empty = await runTaskTests(task, null, options);
  const ref = await runTaskTests(task, join(task.dir, 'hidden/reference.patch'), options);
  for (const [name, r] of [['empty', empty], ['reference', ref]]) {
    if (r.infra) return { error: `${name} run: ${r.error}` };
    if (r.applyFailed) return { error: `${name} patch does not apply` };
    if (r.timedOut) return { error: `${name} run timed out` };
  }
  const base = deriveBaseline(empty, ref);
  if (!base.f2p.length) return { error: 'no fail-to-pass tests' };
  const refScore = scoreFromSets(ref, base);
  if (refScore.score !== 1) return { error: 'reference does not pass every test' };
  return { base };
}

export async function gradeTask(task, patchPath = null, options) {
  const { base, error } = await establishBaseline(task, options);
  if (error) return { task: task.id, score: null, f2pPass: null, f2pTot: null, p2pPass: null, p2pTot: null, error };
  const res = await runTaskTests(task, patchPath, options);
  const s = scoreFromSets(res, base);
  return { task: task.id, score: s.score, f2pPass: s.f2pPass, f2pTot: s.f2pTot, p2pPass: s.p2pPass, p2pTot: s.p2pTot, ...(res.infra ? { error: res.error } : {}) };
}
