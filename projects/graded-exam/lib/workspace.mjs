import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { join, dirname } from 'node:path';
import { privateDir } from './io.mjs';

// Extract only ordinary files/directories. Never let tar links, traversal, hidden
// grading material, or a supplied repository enter a workspace.
export async function extractWorkspace(archive, destination) {
  const data = await readFile(archive);
  if (data.length > 256 * 1024 * 1024) throw new Error('Archive too large');
  const entries = []; let longName, pax = {};
  const string = b => b.toString('utf8').replace(/\0.*$/s, '');
  const number = b => { const s = string(b).trim(); if (s && !/^[0-7]+$/.test(s)) throw new Error('Unsupported tar number'); return parseInt(s || '0', 8); };
  for (let pos = 0; pos + 512 <= data.length;) {
    const header = data.subarray(pos, pos + 512); pos += 512;
    if (header.every(n => n === 0)) break;
    const sum = header.reduce((s, n, i) => s + (i >= 148 && i < 156 ? 32 : n), 0);
    if (sum !== number(header.subarray(148, 156))) throw new Error('Tar checksum mismatch');
    const size = number(header.subarray(124, 136));
    if (!Number.isSafeInteger(size) || pos + size > data.length) throw new Error('Truncated tar');
    const body = data.subarray(pos, pos + size); pos += Math.ceil(size / 512) * 512;
    const type = string(header.subarray(156, 157));
    if (type === 'L') { longName = string(body); continue; }
    if (type === 'x' || type === 'g') {
      const fields = {}; let p = 0;
      while (p < body.length) { const space = body.indexOf(32, p), len = Number(body.subarray(p, space).toString()); if (space < p || !Number.isInteger(len) || len <= space - p + 1 || p + len > body.length) throw new Error('Invalid PAX'); const kv = body.subarray(space + 1, p + len - 1).toString(), eq = kv.indexOf('='); fields[kv.slice(0, eq)] = kv.slice(eq + 1); p += len; }
      if (type === 'g' && Object.keys(fields).some(k => ['path', 'linkpath', 'size'].includes(k))) throw new Error('Unsupported global PAX');
      if (type === 'x') pax = fields;
      continue;
    }
    const prefix = string(header.subarray(345, 500));
    const raw = pax.path || longName || (prefix ? prefix + '/' : '') + string(header.subarray(0, 100));
    pax = {}; longName = undefined;
    const name = raw.replace(/^(\.\/)+/, '').replace(/\/$/, '');
    if (!['', '0', '5'].includes(type)) throw new Error('Tar links and special files are forbidden');
    if (!name || name === '.') { if (type !== '5') throw new Error('Invalid tar root'); continue; }
    const parts = name.split('/');
    if (name.startsWith('/') || name.includes('\\') || /[\x00-\x1f]/.test(name) || parts.some(p => !p || ['..', '.', 'hidden', '.git'].includes(p))) throw new Error('Unsafe or hidden archive path');
    entries.push({ name, body, directory: type === '5', mode: number(header.subarray(100, 108)) });
  }
  await privateDir(destination);
  for (const e of entries) {
    const path = join(destination, e.name);
    await mkdir(dirname(path), { recursive: true, mode: 0o700 });
    if (e.directory) await mkdir(path, { recursive: true, mode: 0o700 });
    else await writeFile(path, e.body, { flag: 'wx', mode: e.mode & 0o111 ? 0o700 : 0o600 });
  }
}
