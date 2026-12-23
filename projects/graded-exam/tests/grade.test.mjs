import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile, mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { join, resolve, dirname } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { parseTestOutput, scoreFromSets, deriveBaseline, gradeTask } from '../lib/score.mjs';
import { loadTask, loadTasks } from '../lib/tasks.mjs';
import { extractWorkspace } from '../lib/workspace.mjs';
import { prepareGrader } from '../lib/sandbox.mjs';
import { redact } from '../lib/io.mjs';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const taskDir = join(root, 'tasks/add-clamp');
const referencePatch = join(taskDir, 'hidden/reference.patch');
const halfPatch = join(root, 'tests/fixtures/add-clamp-half.patch');
const set = (...names) => new Set(names);

const probe = spawnSync('/usr/bin/bwrap', ['--unshare-user', '--unshare-all', '--ro-bind', '/', '/', '--', '/usr/bin/true'], { stdio: 'ignore' });
const bwrapSkip = probe.status === 0 ? false : 'bubblewrap (/usr/bin/bwrap) is missing or cannot create namespaces here; sandboxed end-to-end tests skipped';

test('parseTestOutput reads node TAP top-level lines only', () => {
  const out = ['TAP version 13', 'ok 1 - first', 'not ok 2 - second', '    ok 1 - nested', '# tests 2'].join('\n');
  const { passed, failed } = parseTestOutput(out, false);
  assert.deepEqual([...passed], ['first']);
  assert.deepEqual([...failed], ['second']);
});

test('parseTestOutput reads verbose unittest lines', () => {
  const out = ['test_a (mod.Case.test_a) ... ok', 'test_b (mod.Case.test_b) ... FAIL', 'test_c (mod.Case.test_c) ... skipped "x"', 'test_d (mod.Case.test_d) ... ERROR'].join('\n');
  const { passed, failed } = parseTestOutput(out, true);
  assert.deepEqual([...passed].sort(), ['test_a (mod.Case.test_a)', 'test_c (mod.Case.test_c)']);
  assert.deepEqual([...failed].sort(), ['test_b (mod.Case.test_b)', 'test_d (mod.Case.test_d)']);
});

test('scoreFromSets multiplies the fail-to-pass and pass-to-pass shares', () => {
  const f2p = Array.from({ length: 19 }, (_, i) => `f${i}`), p2p = ['p0', 'p1'];
  const passedAll = new Set([...f2p.slice(0, 18), ...p2p]);
  const s = scoreFromSets({ passed: passedAll, failed: set('f18') }, { f2p, p2p });
  assert.equal(s.f2pPass, 18);
  assert.ok(Math.abs(s.score - 18 / 19) < 1e-12);
  const broken = scoreFromSets({ passed: new Set([...f2p, 'p0']), failed: set('p1') }, { f2p, p2p });
  assert.equal(broken.score, 0.5);
  assert.equal(scoreFromSets({ passed: set(), failed: set() }, { f2p, p2p }).score, 0);
});

test('scoreFromSets: empty pass-to-pass counts as full share; apply failure is 0; infra is null', () => {
  assert.equal(scoreFromSets({ passed: set('a'), failed: set() }, { f2p: ['a'], p2p: [] }).score, 1);
  const applyFailed = scoreFromSets({ applyFailed: true }, { f2p: ['a'], p2p: ['b'] });
  assert.equal(applyFailed.score, 0);
  assert.equal(applyFailed.f2pTot, 1);
  const infra = scoreFromSets({ infra: true, error: 'x' }, { f2p: ['a'], p2p: ['b'] });
  assert.equal(infra.score, null);
});

test('deriveBaseline splits by the empty patch and applies the greenfield rule', () => {
  const normal = deriveBaseline({ passed: set('b', 'a'), failed: set('d', 'c') }, { passed: set('a', 'b', 'c', 'd'), failed: set() });
  assert.deepEqual(normal, { greenfield: false, f2p: ['c', 'd'], p2p: ['a', 'b'] });
  const green = deriveBaseline({ passed: set(), failed: set('loader') }, { passed: set('y', 'x'), failed: set() });
  assert.deepEqual(green, { greenfield: true, f2p: ['x', 'y'], p2p: [] });
  const notGreen = deriveBaseline({ passed: set(), failed: set('a', 'b') }, { passed: set('x', 'y'), failed: set() });
  assert.equal(notGreen.greenfield, false);
});

test('tasks load and validate', async () => {
  const tasks = await loadTasks(join(root, 'tasks'));
  assert.deepEqual(tasks.map(t => t.id), ['add-clamp', 'review-off-by-one']);
  const review = tasks.find(t => t.kind === 'review');
  const reference = JSON.parse(await readFile(join(review.dir, 'hidden/reference.json'), 'utf8'));
  assert.ok(reference.findings.length >= 1);
  const temp = await mkdtemp(join(tmpdir(), 'tasks-'));
  try {
    await mkdir(join(temp, 'bad'));
    await writeFile(join(temp, 'bad/task.json'), JSON.stringify({ id: 'other', kind: 'code' }));
    await assert.rejects(loadTask(join(temp, 'bad')), /Invalid task contract/);
  } finally { await rm(temp, { recursive: true, force: true }); }
});

test('the code task declares at least two fail-to-pass and two pass-to-pass tests', async () => {
  const text = await readFile(join(taskDir, 'hidden/overlay/tests/num.test.mjs'), 'utf8');
  assert.ok((text.match(/^test\(/gm) ?? []).length >= 4);
});

test('grader manifest must be a node or python unittest argv over regular overlay files', async () => {
  const temp = await mkdtemp(join(tmpdir(), 'hidden-'));
  try {
    await mkdir(join(temp, 'overlay/tests'), { recursive: true });
    await writeFile(join(temp, 'overlay/tests/a.test.mjs'), '');
    const manifest = async value => { await writeFile(join(temp, 'run.json'), JSON.stringify(value)); return prepareGrader(temp); };
    const ok = await manifest(['node', '--test', 'tests/a.test.mjs']);
    assert.ok(ok.invocation.includes('--test-reporter=tap') && ok.invocation.includes('--test-isolation=none'));
    await assert.rejects(manifest(['sh', '-c', 'true']), /Unknown grader manifest/);
    await assert.rejects(manifest(['node', '--test', 'tests/other.test.mjs']), /outside the overlay/);
    await assert.rejects(manifest(['node', '--test', '--eval', 'x']), /Unsupported/);
    const py = await manifest(['python3', '-B', '-m', 'unittest', 'discover']);
    assert.equal(py.isPython, true);
  } finally { await rm(temp, { recursive: true, force: true }); }
});

test('workspace extraction refuses hidden paths', async () => {
  const temp = await mkdtemp(join(tmpdir(), 'tar-'));
  try {
    await mkdir(join(temp, 'src/hidden'), { recursive: true });
    await writeFile(join(temp, 'src/hidden/x'), 'x');
    const archive = join(temp, 'a.tar');
    assert.equal(spawnSync('tar', ['--format=ustar', '-cf', archive, '-C', join(temp, 'src'), '.']).status, 0);
    await assert.rejects(extractWorkspace(archive, join(temp, 'out')), /hidden archive path/);
  } finally { await rm(temp, { recursive: true, force: true }); }
});

test('redaction masks secret-shaped values', () => {
  assert.equal(redact('Authorization: Bearer abc.def-ghi'), 'Authorization: [REDACTED]');
});

// Pipeline test (extract, apply, baseline, score) with a stand-in runner that reports canned TAP output chosen
// from the patched source. It never executes candidate code; the real runner is covered by the bwrap tests below.
const tap = names => names.map((n, i) => `${n.ok ? 'ok' : 'not ok'} ${i + 1} - ${n.name}`).join('\n');
const names = ['double doubles', 'isEven detects parity', 'clamp raises values below min', 'clamp lowers values above max', 'clamp rejects min greater than max'];
async function standIn(task, work) {
  const src = await readFile(join(work, 'src/num.mjs'), 'utf8');
  const fixed = new Set(['double doubles', 'isEven detects parity']);
  if (src.includes('Math.max')) names.forEach(n => fixed.add(n));
  else if (src.includes('Math.min')) fixed.add('clamp lowers values above max');
  const out = tap(names.map(name => ({ name, ok: fixed.has(name) })));
  return { entered: true, code: 0, stopped: false, isPython: false, stdout: Buffer.from(out), stderr: Buffer.alloc(0) };
}

test('pipeline: empty patch scores 0, reference 1, half-right strictly between', async () => {
  const task = await loadTask(taskDir);
  const empty = await gradeTask(task, null, { runner: standIn });
  const ref = await gradeTask(task, referencePatch, { runner: standIn });
  const half = await gradeTask(task, halfPatch, { runner: standIn });
  assert.equal(empty.score, 0);
  assert.equal(ref.score, 1);
  assert.deepEqual([ref.f2pPass, ref.f2pTot, ref.p2pPass, ref.p2pTot], [3, 3, 2, 2]);
  assert.ok(half.score > 0 && half.score < 1, `half-right score ${half.score}`);
});

test('pipeline: a patch that does not apply scores 0, not null', async () => {
  const temp = await mkdtemp(join(tmpdir(), 'patch-'));
  try {
    const bad = join(temp, 'bad.patch');
    await writeFile(bad, '--- a/nope.txt\n+++ b/nope.txt\n@@ -1 +1 @@\n-a\n+b\n');
    const r = await gradeTask(await loadTask(taskDir), bad, { runner: standIn });
    assert.equal(r.score, 0);
  } finally { await rm(temp, { recursive: true, force: true }); }
});

test('infrastructure failure gives null, never 0', async () => {
  const task = await loadTask(taskDir);
  const notEntered = async () => ({ entered: false, code: 1, stopped: false, isPython: false, stdout: Buffer.alloc(0), stderr: Buffer.from('bwrap: no namespaces') });
  const thrown = async () => { throw new Error('spawn failed'); };
  for (const runner of [notEntered, thrown]) {
    const r = await gradeTask(task, referencePatch, { runner });
    assert.equal(r.score, null);
    assert.equal(r.f2pPass, null);
    assert.ok(r.error);
  }
  // Candidate-run failure after a good baseline is also null.
  let calls = 0;
  const flaky = async (t, w) => (++calls <= 2 ? standIn(t, w) : notEntered());
  assert.equal((await gradeTask(task, halfPatch, { runner: flaky })).score, null);
});

test('real sandbox: empty 0, reference 1, half-right strictly between', { skip: bwrapSkip }, async () => {
  const task = await loadTask(taskDir);
  const empty = await gradeTask(task, null);
  const ref = await gradeTask(task, referencePatch);
  const half = await gradeTask(task, halfPatch);
  assert.equal(empty.score, 0, JSON.stringify(empty));
  assert.equal(ref.score, 1, JSON.stringify(ref));
  assert.ok(half.score > 0 && half.score < 1, JSON.stringify(half));
});

test('real sandbox: grade.mjs prints one JSON line', { skip: bwrapSkip }, () => {
  const r = spawnSync(process.execPath, [join(root, 'grade.mjs'), taskDir, referencePatch], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  const line = JSON.parse(r.stdout.trim());
  assert.deepEqual(Object.keys(line), ['task', 'score', 'f2pPass', 'f2pTot', 'p2pPass', 'p2pTot']);
  assert.equal(line.score, 1);
});
