import { mkdir, writeFile, readFile, chmod } from 'node:fs/promises';
import { dirname } from 'node:path';
import { spawn } from 'node:child_process';

export const secrets = new Set();
export function rememberSecret(value) { if (typeof value === 'string' && value) secrets.add(value); return value; }
export function redact(value) {
  let text = String(value);
  for (const secret of secrets) text = text.split(secret).join('[REDACTED]');
  return text.replace(/\b(?:sk-|xai-|sk_ant_|sk-ant-|ghp_|github_pat_|AIza)[A-Za-z0-9_\-]{8,}/g, '[REDACTED]')
    .replace(/\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/g, '[REDACTED]')
    .replace(/((?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|authorization)["']?\s*[:=]\s*["']?)(?:Bearer\s+)?[^\s"',;}]+/gi, '$1[REDACTED]')
    .replace(/\bBearer\s+[A-Za-z0-9._~+\/-]+=*/gi, 'Bearer [REDACTED]');
}
export function clean(value) {
  if (typeof value === 'string') return redact(value);
  if (Array.isArray(value)) return value.map(clean);
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([k, v]) => [redact(k), clean(v)]));
  return value;
}
export async function privateDir(path) { await mkdir(path, { recursive: true, mode: 0o700 }); await chmod(path, 0o700); }
export async function save(path, data) {
  await privateDir(dirname(path));
  await writeFile(path, Buffer.isBuffer(data) ? data : typeof data === 'string' ? redact(data) : JSON.stringify(clean(data), null, 2) + '\n', { mode: 0o600 });
  await chmod(path, 0o600);
}
export async function json(path, fallback) {
  try { return JSON.parse(await readFile(path, 'utf8')); } catch (e) { if (e.code === 'ENOENT' && arguments.length > 1) return fallback; throw e; }
}
// Runs a child in its own process group; the whole group is killed on timeout, abort or output overflow.
export function command(cmd, args, { cwd, env = {}, timeoutMs = 30000, signal, input, limit = 64 * 1024 * 1024 } = {}) {
  return new Promise((resolve, reject) => {
    let child, timer, stopped = false, size = 0, out = [], err = [];
    const kill = () => { stopped = true; try { process.kill(-child.pid, 'SIGKILL'); } catch {} };
    if (signal?.aborted) return resolve({ code: null, stdout: Buffer.alloc(0), stderr: Buffer.alloc(0), stopped: true });
    try { child = spawn(cmd, args, { cwd, env: { PATH: process.env.PATH, LANG: 'C.UTF-8', HOME: cwd, GIT_CONFIG_NOSYSTEM: '1', GIT_CONFIG_GLOBAL: '/dev/null', ...env }, detached: true, stdio: ['pipe', 'pipe', 'pipe'] }); }
    catch (e) { reject(e); return; }
    timer = setTimeout(kill, timeoutMs);
    signal?.addEventListener('abort', kill, { once: true });
    child.on('error', e => { clearTimeout(timer); signal?.removeEventListener('abort', kill); reject(e); });
    for (const [stream, chunks] of [[child.stdout, out], [child.stderr, err]]) stream.on('data', data => { size += data.length; if (size > limit) kill(); else chunks.push(data); });
    child.stdin.on('error', () => {}); child.stdin.end(input);
    child.on('close', code => { clearTimeout(timer); signal?.removeEventListener('abort', kill); resolve({ code, stdout: Buffer.concat(out), stderr: Buffer.concat(err), stopped }); });
  });
}
export async function git(cwd, args, options = {}) {
  const result = await command('git', ['-c', 'core.hooksPath=/dev/null', '-c', 'core.autocrlf=false', '-c', 'user.name=grader', '-c', 'user.email=grader@example.invalid', ...args], { cwd, ...options });
  if (result.code !== 0) throw Object.assign(new Error('Git operation failed'), { code: 'GIT_FAILED' });
  return result.stdout;
}
