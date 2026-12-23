import { lstat, readFile, readdir, readlink, realpath } from 'node:fs/promises';
import { join } from 'node:path';
import { command } from './io.mjs';

// Task contract for hidden/:
//   run.json  an argv array starting with ["node", "--test", ...] or ["python3", "-B", "-m", "unittest", ...]
//   overlay/  regular test files only; each is bound read-only at the same relative path over the workspace
// Candidate code runs only here, inside bubblewrap.
const workspace = '/work';
const tools = '/bench-tools';
const entryMarker = Buffer.from('BENCH_GRADE_SANDBOX_ENTERED\n');
const nodePrefix = ['node', '--test'];
const pythonPrefix = ['python3', '-B', '-m', 'unittest'];
const startsWith = (list, prefix) => prefix.every((value, index) => list[index] === value);
const safeRelative = file => /^[A-Za-z0-9._-]+(\/[A-Za-z0-9._-]+)*$/.test(file) && file.split('/').every(part => part !== '.' && part !== '..');

async function overlayFiles(root, relative = '') {
  const files = [];
  for (const entry of await readdir(join(root, relative), { withFileTypes: true })) {
    const name = relative ? `${relative}/${entry.name}` : entry.name;
    if (entry.isDirectory()) files.push(...await overlayFiles(root, name));
    else if (entry.isFile()) files.push(name);
    else throw new Error('Non-regular grader overlay entry');
  }
  return files;
}

async function readRegular(path) {
  if (!(await lstat(path)).isFile()) throw new Error('Non-regular grader input');
  return readFile(path);
}

export async function prepareGrader(hidden) {
  const overlay = join(hidden, 'overlay');
  if (!(await lstat(hidden)).isDirectory() || !(await lstat(overlay)).isDirectory()) throw new Error('Invalid grader directory');
  const fixtures = (await overlayFiles(overlay)).sort();
  if (!fixtures.length || !fixtures.every(safeRelative)) throw new Error('Invalid grader overlay');
  const run = JSON.parse(await readRegular(join(hidden, 'run.json')));
  if (!Array.isArray(run) || !run.every(value => typeof value === 'string')) throw new Error('Invalid grader manifest');
  if (startsWith(run, pythonPrefix)) {
    const rest = run.slice(pythonPrefix.length).filter(value => value !== '-v');
    return { overlay, fixtures, isPython: true, invocation: ['/usr/bin/python3', '-B', '-m', 'unittest', ...rest, '-v'] };
  }
  if (startsWith(run, nodePrefix)) {
    // The TAP reporter without per-file isolation yields one top-level line per test, which the scorer parses.
    const rest = run.slice(nodePrefix.length).filter(value => !/^--test-(isolation|reporter)(=|$)/.test(value));
    for (const value of rest) {
      if (['-e', '-p', '--eval', '--print'].includes(value)) throw new Error('Unsupported grader option');
      if (!value.startsWith('-') && !fixtures.includes(value)) throw new Error('Grader names a test file outside the overlay');
    }
    return { overlay, fixtures, isPython: false, invocation: [`${tools}/node`, '--test', '--test-isolation=none', '--test-reporter=tap', ...rest] };
  }
  throw new Error('Unknown grader manifest');
}

async function assertPlainTargets(cwd, fixtures) {
  for (const relative of fixtures) {
    const components = relative.split('/');
    let path = cwd;
    for (const [index, part] of components.entries()) {
      path = join(path, part);
      let status;
      try { status = await lstat(path); }
      catch (error) { if (error.code !== 'ENOENT') throw error; break; }
      const valid = index === components.length - 1 ? status.isFile() : status.isDirectory();
      if (!valid) throw new Error('Unsafe grader fixture target in candidate workspace');
    }
  }
}

// /bin, /lib and /lib64 point where the host's do, so the dynamic loader is found on both Arch and Debian layouts.
async function systemLayout() {
  const args = [];
  // Some distributions keep a few Node builtins outside the binary; mount only those packages.
  for (const name of ['acorn', 'acorn-walk', 'cjs-module-lexer', 'undici']) {
    args.push('--ro-bind-try', `/usr/share/nodejs/${name}`, `/usr/share/nodejs/${name}`);
  }
  if ((await lstat('/usr/lib64').catch(() => null))?.isDirectory()) args.push('--ro-bind', '/usr/lib64', '/usr/lib64');
  for (const dir of ['/bin', '/lib', '/lib64']) {
    const target = await readlink(dir).catch(() => null);
    if (target) args.push('--symlink', target, dir);
  }
  return args;
}

export async function runGrader(task, cwd, { timeoutMs, signal }) {
  const { overlay, fixtures, isPython, invocation } = await prepareGrader(join(task.dir, 'hidden'));
  await assertPlainTargets(cwd, fixtures);

  // Only executable test fixtures are visible, at their normal import paths.
  // The tests call candidate code in-process, so those fixtures remain
  // readable to that code. The supervisor keeps all other grader inputs outside.
  // Private PID-namespace procfs supports tests that pin paths via /proc/self/fd.
  const args = [
    '--unshare-user', '--unshare-all', '--disable-userns', '--cap-drop', 'ALL',
    '--die-with-parent', '--clearenv',
    '--ro-bind', '/usr/bin', '/usr/bin', '--ro-bind', '/usr/lib', '/usr/lib',
    ...await systemLayout(),
    '--dev', '/dev', '--remount-ro', '/dev', '--proc', '/proc', '--remount-ro', '/proc', '--tmpfs', '/tmp',
    '--bind', cwd, workspace, '--dir', tools,
    '--ro-bind', await realpath(process.execPath), `${tools}/node`,
    ...fixtures.flatMap(file => ['--ro-bind', join(overlay, file), `${workspace}/${file}`]),
    '--remount-ro', '/',
    '--setenv', 'GRADE_DIR', workspace, '--setenv', 'HOME', '/tmp', '--setenv', 'TMPDIR', '/tmp',
    '--setenv', 'PATH', `${tools}:/usr/bin:/bin`, '--setenv', 'LANG', 'C.UTF-8',
    '--setenv', 'GIT_CONFIG_NOSYSTEM', '1', '--setenv', 'GIT_CONFIG_GLOBAL', '/dev/null',
    '--chdir', workspace, '--', '/usr/bin/sh', '-c',
    'printf "%s\\n" BENCH_GRADE_SANDBOX_ENTERED >&2; exec "$@"', 'bench-grader', ...invocation,
  ];
  const result = await command('/usr/bin/bwrap', args, { cwd, timeoutMs: Math.min(timeoutMs, 120_000), signal });
  const entered = result.stderr.subarray(0, entryMarker.length).equals(entryMarker);
  return { ...result, entered, isPython, stderr: entered ? result.stderr.subarray(entryMarker.length) : result.stderr };
}
