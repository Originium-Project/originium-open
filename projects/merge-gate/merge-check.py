#!/usr/bin/env python3
"""Read-only PR self-merge gate. Prints one line per check and a RESULT line."""
import argparse
import datetime
import glob
import json
import math
import os
import pwd
import stat
import re
import shutil
import sqlite3
import subprocess
import sys
import unicodedata
import urllib.parse
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

GH = shutil.which('gh')
DEFAULT_EVENTS = os.path.expanduser('~/.local/state/merge-gate/router/events')
FAMILIES = ['anthropic', 'openai', 'google', 'xai', 'moonshot', 'zhipu', 'deepseek', 'qwen']
MODELS_TABLE_ENV = 'MERGE_GATE_MODELS_TABLE'
DEFAULT_MODELS_TABLE = os.path.expanduser('~/.config/merge-gate/models.json')
MODELS_TABLE_MAX_BYTES = 2 * 1024 * 1024
FAMILY_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
# Maker prefix: leading ASCII letters (>=2) before the first '-', '_', or digit (or end of string).
MAKER_PREFIX_RE = re.compile(r'^([a-z]{2,})(?:[-_0-9]|$)')


def _maker_prefix(model):
    """Return the leading maker-letter prefix before the first '-', '_', or digit, or None."""
    if not isinstance(model, str) or not model:
        return None
    m = MAKER_PREFIX_RE.match(model.lower())
    return m.group(1) if m else None
KEEP = ['credential', 'secret', 'sandbox', 'permission', 'guard', 'hook', 'ssh',
        'acl', 'deploy', 'budget', 'billing', 'credit', 'payment', 'price']
RISK = ['router', 'dispatch', 'engine', 'registry', 'v1-service', 'quota', 'broker', 'transport',
        'auth', 'migrat', 'schema']
DEFAULT_RELEASES = os.path.expanduser('~/.local/share/merge-gate/releases')
VERIFY_REPOS = ['example-org/console', 'example-org/service']
HARNESS_REPO = 'example-org/harness'
HARNESS_REQUIRED_MAIN_JOBS = ('secret-scan', 'tests')
HARNESS_NONBLOCKING_MAIN_JOBS = ('tests-remote',)
BAD_NAMES = ['infra', 'network', 'storage', 'public']

FREEZE_MARKER = os.path.expanduser('~/.local/state/merge-gate/FREEZE')


ALLOWED_FREEZE_CLASSES: frozenset[str] = frozenset(
    {
        "production-fix",
        "security",
        "invariant",
        "pilot-fix",
    }
)

MISSING_OR_INVALID_SUFFIX = " [freeze-class=missing-or-invalid]"
# Fifth, narrow class: "Freeze class: owner-exception TICKET-<n>" is valid ONLY when
# freeze-exceptions.md beside the freeze marker (the only file that may grant one; only the owner adds lines) holds a well-formed line for
# exactly that issue id. Any other id, a missing, unreadable, linked or oversized file, or a malformed line is refused.
FREEZE_EXCEPTIONS = os.path.join(os.path.dirname(FREEZE_MARKER), 'freeze-exceptions.md')
_OWNER_EXCEPTION_RE = re.compile(r"owner-exception (TICKET-[1-9][0-9]{0,6})")
_EXCEPTION_LINE_RE = re.compile(
    r"- (TICKET-[1-9][0-9]{0,6}) \| [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z \| [^|]+ \| "
    r"approval \(verbatim\): \"[^\"]+\" \| scope: \S.*")
_EXCEPTIONS_MAX_BYTES = 64 * 1024


def owner_exception_granted(issue: str, path: str | os.PathLike[str] | None = None,
                            line_filter: Callable[[str], bool] | None = None) -> bool:
    """True only when the exceptions file is a small regular file with a well-formed line for exactly this issue id."""
    path = FREEZE_EXCEPTIONS if path is None else path
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _EXCEPTIONS_MAX_BYTES:
            return False
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as handle:
            data = handle.read(_EXCEPTIONS_MAX_BYTES + 1)
        text = data.decode('utf-8')
    except (OSError, UnicodeDecodeError, TypeError, ValueError):
        return False
    if len(data) > _EXCEPTIONS_MAX_BYTES:
        return False
    for line in text.splitlines():
        match = _EXCEPTION_LINE_RE.fullmatch(line.rstrip())
        if match and match.group(1) == issue and (line_filter is None or line_filter(line.rstrip())):
            return True
    return False
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_QUOTED_LINE_RE = re.compile(r"^[ ]{0,3}>")
_LIST_ITEM_RE = re.compile(r"^[ ]{0,3}(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)")
_ATX_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}(?:[ \t]|$)")
_SETEXT_UNDERLINE_RE = re.compile(r"^[ ]{0,3}(?:=+|-+)[ \t]*$")


@dataclass(frozen=True)
class FreezePolicyResult:
    """Result of evaluating the feature-freeze policy."""

    active: bool
    allowed: bool
    freeze_class: str | None
    reason: str
    suffix: str


def _split_crlf_lines(body: str) -> list[str]:
    """Split text only on literal CR/LF boundaries."""
    return body.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _is_closing_fence(line: str, fence_char: str, fence_len: int) -> bool:
    """Return True if line is a legal CommonMark closing code fence."""
    idx = 0
    length = len(line)
    while idx < length and idx < 3 and line[idx] == " ":
        idx += 1
    run = 0
    while idx < length and line[idx] == fence_char:
        run += 1
        idx += 1
    if run < fence_len:
        return False
    while idx < length:
        if line[idx] not in (" ", "\t"):
            return False
        idx += 1
    return True


def _scan_html_comments(line: str, in_comment: bool) -> tuple[bool, bool]:
    """Scan a line for HTML comment boundaries, returning (touched_comment, next_in_comment)."""
    pos = 0
    touched = in_comment
    length = len(line)
    while pos < length:
        if in_comment:
            close_idx = line.find("-->", pos)
            if close_idx == -1:
                return True, True
            in_comment = False
            pos = close_idx + 3
        else:
            open_idx = line.find("<!--", pos)
            if open_idx == -1:
                break
            touched = True
            in_comment = True
            pos = open_idx + 4
    return touched, in_comment


def _iter_standalone_plain_lines(body: str) -> list[str]:
    """Return lines that are standalone plain Markdown text outside fences, comments, containers, and headings."""
    plain_lines: list[str] = []
    paragraph_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    in_comment = False
    in_container = False

    def flush_paragraph() -> None:
        if paragraph_lines:
            plain_lines.extend(paragraph_lines)
            paragraph_lines.clear()

    for line in _split_crlf_lines(body):
        if fence_char is not None:
            flush_paragraph()
            if _is_closing_fence(line, fence_char, fence_len):
                fence_char = None
                fence_len = 0
            in_container = False
            continue

        fence_match = None if in_comment else _FENCE_OPEN_RE.match(line)
        if fence_match:
            marker, info = fence_match.group(1), fence_match.group(2)
            # CommonMark: backtick fence info strings cannot contain backticks.
            if marker[0] == "~" or "`" not in info:
                flush_paragraph()
                fence_char = marker[0]
                fence_len = len(marker)
                in_container = False
                continue

        touched_comment, in_comment = _scan_html_comments(line, in_comment)
        if touched_comment:
            flush_paragraph()
            in_container = False
            continue

        if not line.strip(" \t"):
            flush_paragraph()
            in_container = False
            continue

        if _QUOTED_LINE_RE.match(line) or _LIST_ITEM_RE.match(line):
            flush_paragraph()
            in_container = True
            continue

        if _ATX_HEADING_RE.match(line):
            flush_paragraph()
            in_container = False
            continue

        if line[0] in (" ", "\t"):
            flush_paragraph()
            continue

        if in_container:
            # Lazy continuation of a quoted or list container without an intervening blank line.
            continue

        if _SETEXT_UNDERLINE_RE.match(line):
            paragraph_lines.clear()
            continue

        paragraph_lines.append(line)

    flush_paragraph()
    return plain_lines


def _extract_declarations(
    body: str,
    unfenced_line_filter: Callable[[str], Iterable[str]] | None = None,
    exceptions_path: str | os.PathLike[str] | None = None,
) -> list[tuple[str, str]]:
    """Extract standalone Freeze class declaration lines outside fences/comments."""
    declarations: list[tuple[str, str]] = []
    filtered_body = "\n".join(unfenced_line_filter(body)) if unfenced_line_filter is not None else body
    lines = _iter_standalone_plain_lines(filtered_body)

    for line in lines:
        if line.lower().startswith("freeze class:"):
            if line.startswith("Freeze class: "):
                candidate = line[len("Freeze class: ") :]
                if candidate in ALLOWED_FREEZE_CLASSES:
                    declarations.append(("valid", candidate))
                    continue
                owner = _OWNER_EXCEPTION_RE.fullmatch(candidate)
                if owner and owner_exception_granted(owner.group(1), exceptions_path):
                    declarations.append(("valid", candidate))
                    continue
            declarations.append(("invalid", line))

    return declarations


def evaluate_freeze_policy(
    sentinel_path: str | os.PathLike[str],
    base_ref: object,
    body: object,
    unfenced_line_filter: Callable[[str], Iterable[str]] | None = None,
    exceptions_path: str | os.PathLike[str] | None = None,
) -> FreezePolicyResult:
    """Evaluate whether a PR is allowed under the local feature-freeze sentinel."""
    try:
        os.lstat(sentinel_path)
    except FileNotFoundError:
        return FreezePolicyResult(
            active=False,
            allowed=True,
            freeze_class=None,
            reason="freeze-inactive",
            suffix="",
        )
    except (OSError, TypeError, ValueError):
        return FreezePolicyResult(
            active=True,
            allowed=False,
            freeze_class=None,
            reason="sentinel-stat-error",
            suffix=MISSING_OR_INVALID_SUFFIX,
        )

    if (
        not isinstance(base_ref, str)
        or not base_ref.strip()
        or base_ref != base_ref.strip()
        or "\x00" in base_ref
    ):
        return FreezePolicyResult(
            active=True,
            allowed=False,
            freeze_class=None,
            reason="unverifiable-base",
            suffix=MISSING_OR_INVALID_SUFFIX,
        )

    if base_ref.startswith("track2/"):
        declarations = (
            _extract_declarations(body, unfenced_line_filter=unfenced_line_filter, exceptions_path=exceptions_path)
            if isinstance(body, str) and "\x00" not in body
            else []
        )
        label = declarations[0][1] if len(declarations) == 1 and declarations[0][0] == "valid" else None
        return FreezePolicyResult(
            active=True,
            allowed=False,
            freeze_class=label,
            reason="track2-base-refused",
            suffix=f" [freeze-class={label}]" if label else MISSING_OR_INVALID_SUFFIX,
        )

    if not isinstance(body, str) or "\x00" in body:
        return FreezePolicyResult(
            active=True,
            allowed=False,
            freeze_class=None,
            reason="malformed-body",
            suffix=MISSING_OR_INVALID_SUFFIX,
        )

    declarations = _extract_declarations(body, unfenced_line_filter=unfenced_line_filter, exceptions_path=exceptions_path)
    if not declarations:
        return FreezePolicyResult(
            active=True,
            allowed=False,
            freeze_class=None,
            reason="missing-freeze-class",
            suffix=MISSING_OR_INVALID_SUFFIX,
        )

    if len(declarations) > 1:
        return FreezePolicyResult(
            active=True,
            allowed=False,
            freeze_class=None,
            reason="ambiguous-freeze-class",
            suffix=MISSING_OR_INVALID_SUFFIX,
        )

    kind, value = declarations[0]
    if kind != "valid":
        return FreezePolicyResult(
            active=True,
            allowed=False,
            freeze_class=None,
            reason="invalid-freeze-class",
            suffix=MISSING_OR_INVALID_SUFFIX,
        )

    return FreezePolicyResult(
        active=True,
        allowed=True,
        freeze_class=value,
        reason="freeze-class-allowed",
        suffix=f" [freeze-class={value}]",
    )


class GhError(Exception):
    pass


def gh_json(path, paginate=False):
    if not GH or not os.path.isabs(GH):
        raise GhError('gh not found')
    cmd = [GH, 'api', '-H', 'Accept: application/vnd.github+json',
           *(['--paginate', '--slurp'] if paginate else []), path]
    try:
        r = subprocess.run(cmd, shell=False, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise GhError('timeout')
    except OSError:
        raise GhError('cannot run gh')
    if r.returncode != 0:
        raise GhError('gh exit %d' % r.returncode)
    try:
        data = json.loads(r.stdout)
    except ValueError:
        raise GhError('bad json')
    if paginate:
        if not isinstance(data, list):
            raise GhError('bad json')
        flat = []
        for p in data:
            flat.extend(p) if isinstance(p, list) else flat.append(p)
        return flat
    return data


class Usage(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Usage('arguments')


def _reject_repeats(argv):
    # Desktop fix only: argparse keeps the last value of a repeated identity option, so refuse repeats first.
    seen = set()
    for t in argv:
        if isinstance(t, str) and t.startswith('--'):
            k = t.split('=', 1)[0]
            if k in ('--pr', '--sha', '--role', '--repo'):
                if k in seen:
                    raise Usage('desktop-red-main-fix')
                seen.add(k)


def parse(argv):
    argv = sys.argv[1:] if argv is None else argv
    if any(isinstance(t, str) and t.split('=', 1)[0] == '--desktop-red-main-fix' for t in argv):
        _reject_repeats(argv)
    p = Parser(add_help=False, allow_abbrev=False)
    p.add_argument('--repo', required=True)
    p.add_argument('--pr', required=True)
    p.add_argument('--sha', required=True)
    p.add_argument('--role', required=True)
    p.add_argument('--review', action='append', default=[])
    p.add_argument('--writer-family', action='append', default=[])
    p.add_argument('--red-main-fix', action='append', default=None)
    p.add_argument('--desktop-red-main-fix', action='append', default=None)
    try:
        a = p.parse_args(argv)
    except SystemExit:
        raise Usage('arguments')
    if not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9._-]+', a.repo):
        raise Usage('repo')
    if not re.fullmatch(r'[1-9][0-9]{0,6}', a.pr):
        raise Usage('pr')
    a.pr = int(a.pr)
    if not re.fullmatch(r'[0-9a-f]{40}', a.sha):
        raise Usage('sha')
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', a.role):
        raise Usage('role')
    if a.red_main_fix is not None:
        ids = set()
        for v in a.red_main_fix:
            for part in v.split(','):
                if not re.fullmatch(r'[1-9][0-9]{0,19}', part):
                    raise Usage('red-main-fix')
                ids.add(int(part))
        a.red_main_fix = ids
    if a.desktop_red_main_fix is not None:
        # One exact declaration PR@main-sha: harness repo only, same PR, never mixed with the numeric GitHub fix.
        if len(a.desktop_red_main_fix) != 1 or a.red_main_fix is not None or a.repo != HARNESS_REPO:
            raise Usage('desktop-red-main-fix')
        m = re.fullmatch(r'([1-9][0-9]{0,6})@([0-9a-f]{40})', a.desktop_red_main_fix[0])
        if not m or int(m.group(1)) != a.pr:
            raise Usage('desktop-red-main-fix')
        a.desktop_red_main_fix = (int(m.group(1)), m.group(2))
    for r in a.review:
        if not re.fullmatch(r'[0-9a-f]{8}[0-9a-f-]{0,28}', r):
            raise Usage('review')
    allowed_families = accepted_families() if a.writer_family else ()
    for f in a.writer_family:
        if f not in allowed_families:
            raise Usage('writer-family')
    return a


def safe(t):
    if isinstance(t, str) and re.fullmatch(r'[A-Za-z0-9._/+:-]{1,120}', t) and '@' not in t:
        return t
    return '<redacted>'


def jname(t):
    if not isinstance(t, str):
        return '<non-string>'
    o = []
    for ch in t[:120]:
        if ch in '\\"\'':
            o.append('\\' + ch)
        elif ch.isprintable():
            o.append(ch)
        else:
            n = ord(ch)
            o.append('\\x%02x' % n if n < 256 else '\\u%04x' % n if n < 65536 else '\\U%08x' % n)
    return ''.join(o)


def isn(x):
    return type(x) is int


def num(x):
    return '%d' % x if isn(x) else '?'


# Agent instruction files are never docs (v1.2).
AGENT_DOT_PREFIX = '.'  # any segment starting with this
AGENT_BASENAME_PREFIXES = ('agent', 'claude', 'gemini', 'copilot', 'cursor', 'warp', 'qwen', 'crush')  # lowercase basename prefixes
ROOT_DOC_PREFIXES = ('readme', 'changelog', 'contributing', 'license', 'security', 'code_of_conduct',
                     'code-of-conduct', 'notice', 'authors')  # root doc words, matched on a word boundary (v1.2c)
AGENT_BASENAMES = ('skill.md',)  # lowercase exact basenames
AGENT_DIRS = ('prompts', 'skills', 'agents')  # lowercase directory segments


def doc_kind(p):
    """'doc', 'root-unlisted' (root file outside ROOT_DOC_PREFIXES) or None (not a doc)."""
    # Allowlist (fail closed): ASCII letters, digits, . _ - space and /; no empty, '.' or '..' segment, and no
    # segment that starts or ends with a space or ends with a dot (so lower() equals casefold, no look-alikes).
    if not re.fullmatch(r'[A-Za-z0-9._ /-]+', p):
        return None
    segs = p.split('/')
    if any(s in ('', '.', '..') or s[0] == ' ' or s[-1] in ' .' for s in segs):
        return None
    base = segs[-1].lower()
    listed = any(base == w or base.startswith((w + '.', w + '-', w + '_')) for w in ROOT_DOC_PREFIXES)
    bare = len(segs) == 1 and '.' not in base and listed  # extensionless allowlisted root file (v1.2c)
    if not (bare or segs[-1].endswith(('.md', '.txt', '.rst'))):
        return None
    if any(s.startswith(AGENT_DOT_PREFIX) for s in segs):
        return None
    if base.startswith(AGENT_BASENAME_PREFIXES) or base in AGENT_BASENAMES:
        return None
    if any(s.lower() in AGENT_DIRS for s in segs[:-1]):
        return None
    if len(segs) == 1 and not listed:
        return 'root-unlisted'
    return 'doc'


def is_doc(p):
    return doc_kind(p) == 'doc'


def is_test(p):
    segs = p.split('/')
    base = segs[-1]
    return ('tests' in segs[:-1] or 'test' in segs[:-1] or bool(re.fullmatch(
        r'test_.*\.py|.*_test\.py|.*\.test\.mjs|.*\.test\.js', base)))


def is_ui(p):
    return p.endswith('.css') or p.endswith('.html') or 'web/' in p


def listpaths(paths):
    s = ', '.join(safe(p) for p in paths[:5])
    return s + (' +%d more' % (len(paths) - 5) if len(paths) > 5 else '')


def _resolve_models_table_path(table_path=None):
    if table_path is not None:
        return table_path
    env = os.environ.get(MODELS_TABLE_ENV)
    if env is not None:
        return env if env else None
    return DEFAULT_MODELS_TABLE


def _load_model_table(table_path=None):
    """Read-only, fail-closed loader for models.json. Returns (by_pair, by_model, by_prefix, families).
    Any missing, unreadable, oversized, malformed, or contradictory table returns ({}, {}, {}, frozenset()).
    In by_prefix, a prefix mapping to a single family stores that family string; an ambiguous prefix
    (>=2 families under one prefix) stores None so callers fail closed to 'unknown'."""
    path = _resolve_models_table_path(table_path)
    if not path:
        return {}, {}, {}, frozenset()
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
    except OSError:
        return {}, {}, {}, frozenset()
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MODELS_TABLE_MAX_BYTES:
            os.close(fd)
            return {}, {}, {}, frozenset()
        with os.fdopen(fd, 'rb') as f:
            raw = f.read(MODELS_TABLE_MAX_BYTES + 1)
        if len(raw) > MODELS_TABLE_MAX_BYTES:
            return {}, {}, {}, frozenset()
        data = json.loads(raw.decode('utf-8'))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return {}, {}, {}, frozenset()
    if not isinstance(data, list):
        return {}, {}, {}, frozenset()
    by_pair = {}
    model_fams = {}
    prefix_fams = {}
    fams = set()
    for entry in data:
        if not isinstance(entry, dict):
            return {}, {}, {}, frozenset()
        model = entry.get('model')
        route = entry.get('route')
        if not (isinstance(model, str) and model and model == model.strip()):
            return {}, {}, {}, frozenset()
        if not isinstance(route, dict):
            return {}, {}, {}, frozenset()
        provider = route.get('provider')
        fam = route.get('family')
        if not (isinstance(provider, str) and provider and provider == provider.strip()):
            return {}, {}, {}, frozenset()
        if not (isinstance(fam, str) and fam != 'unknown' and FAMILY_NAME_RE.fullmatch(fam)):
            return {}, {}, {}, frozenset()
        pair = (provider, model)
        if pair in by_pair and by_pair[pair] != fam:
            return {}, {}, {}, frozenset()
        by_pair[pair] = fam
        model_fams.setdefault(model, set()).add(fam)
        prefix = _maker_prefix(model)
        if prefix is not None:
            prefix_fams.setdefault(prefix, set()).add(fam)
        fams.add(fam)
    # Only expose model-id-only lookup when every row for that model agrees on its family.
    by_model = {m: next(iter(fs)) for m, fs in model_fams.items() if len(fs) == 1}
    # Ambiguous maker prefix (>=2 families) maps to None -> fail closed to 'unknown'.
    by_prefix = {p: (next(iter(fs)) if len(fs) == 1 else None) for p, fs in prefix_fams.items()}
    return by_pair, by_model, by_prefix, frozenset(fams)


def accepted_families(table_path=None):
    """Built-in FAMILIES plus valid families from the model table (fail closed to built-in list)."""
    _, _, _, extra = _load_model_table(table_path)
    return list(dict.fromkeys(list(FAMILIES) + sorted(extra)))


def family(provider, model, table_path=None):
    provider = provider if isinstance(provider, str) else ''
    model = model if isinstance(model, str) else ''
    if model:
        by_pair, by_model, by_prefix, _ = _load_model_table(table_path)
        if (provider, model) in by_pair:
            return by_pair[(provider, model)]
        if model in by_model:
            return by_model[model]
        prefix = _maker_prefix(model)
        if prefix is not None and prefix in by_prefix:
            resolved = by_prefix[prefix]
            return resolved if resolved is not None else 'unknown'
    if provider in ('anthropic', 'anthropic-api') \
            or re.match(r'claude[-_]', model, re.I):
        return 'anthropic'
    if provider == 'openai' or re.match(r'gpt[-_]', model, re.I):
        return 'openai'
    if re.match(r'^google($|-)', provider) or re.match(r'gemini[-_]', model, re.I):
        return 'google'
    if provider == 'xai' or re.match(r'grok[-_]', model, re.I):
        return 'xai'
    for pre, fam in (('kimi[-_]', 'moonshot'), ('glm[-_]', 'zhipu'), ('deepseek[-_]', 'deepseek'),
                     ('qwen', 'qwen')):
        if re.match(pre, model, re.I):
            return fam
    return 'unknown'


STORE_ENV = 'MERGE_GATE_STORE_DB'
EVIDENCE_KEY_PREFIX = 'evidence:'
EVIDENCE_KEY_END = 'evidence;'
EVIDENCE_KEY_RE = re.compile(
    r'^evidence:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$'
)


class EvidenceStoreError(Exception):
    """Raised when a configured broker SQLite evidence store fails closed."""


def _resolve_store_db(store_db):
    if store_db is None:
        raw = os.environ.get(STORE_ENV, '')
        return raw if raw else None
    return store_db if store_db else None


def _validate_store_schema(conn):
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('schema_version', 'entries')"
        ).fetchall()
    }
    if tables != {'schema_version', 'entries'}:
        raise EvidenceStoreError('missing required tables')
    sv_cols = [row[1] for row in conn.execute('PRAGMA table_info(schema_version)').fetchall()]
    if set(sv_cols) < {'version', 'applied_at'}:
        raise EvidenceStoreError('invalid schema_version columns')
    ent_cols = [row[1] for row in conn.execute('PRAGMA table_info(entries)').fetchall()]
    if set(ent_cols) < {'collection', 'key', 'value_json'}:
        raise EvidenceStoreError('invalid entries columns')
    versions = conn.execute('SELECT version, applied_at FROM schema_version').fetchall()
    if len(versions) != 1:
        raise EvidenceStoreError('schema_version must contain exactly one row')
    ver, applied_at = versions[0]
    if type(ver) is not int or ver != 1:
        raise EvidenceStoreError('unsupported schema version')
    if type(applied_at) is not int:
        raise EvidenceStoreError('invalid schema_version applied_at')


def load_sqlite_events(store_db, rid):
    """Read published reviewSubjects evidence rows in ascending seq order from a WAL-aware read-only snapshot."""
    if not isinstance(store_db, str) or not store_db or '\x00' in store_db:
        raise EvidenceStoreError('invalid store path')
    try:
        st = os.lstat(store_db)
    except OSError as exc:
        raise EvidenceStoreError('store unavailable: %s' % (exc.strerror or 'os error')) from exc
    if stat.S_ISLNK(st.st_mode):
        raise EvidenceStoreError('store path is a symlink')
    if not stat.S_ISREG(st.st_mode):
        raise EvidenceStoreError('store path is not a regular file')
    try:
        resolved = Path(store_db).resolve(strict=True)
        uri = resolved.as_uri() + '?mode=ro'
    except (OSError, ValueError) as exc:
        raise EvidenceStoreError('invalid store URI') from exc

    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0, isolation_level=None)
        conn.execute('PRAGMA busy_timeout = 2000')
        conn.execute('BEGIN')
        _validate_store_schema(conn)
        rows = conn.execute(
            'SELECT key, value_json FROM entries '
            'WHERE collection = ? AND key >= ? AND key < ? ORDER BY key',
            ('reviewSubjects', EVIDENCE_KEY_PREFIX, EVIDENCE_KEY_END),
        ).fetchall()
    except EvidenceStoreError:
        raise
    except sqlite3.Error as exc:
        raise EvidenceStoreError('sqlite error: %s' % (type(exc).__name__,)) from exc
    finally:
        if conn is not None:
            try:
                conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
            try:
                conn.close()
            except sqlite3.Error:
                pass

    parsed = []
    seen_seqs = {}
    seen_ids = {}
    for key, value_json in rows:
        if not isinstance(key, str):
            raise EvidenceStoreError('non-string evidence key')
        m = EVIDENCE_KEY_RE.fullmatch(key)
        if not m:
            raise EvidenceStoreError('malformed evidence key')
        event_id = m.group(1)
        if not isinstance(value_json, str):
            raise EvidenceStoreError('non-string evidence payload')
        try:
            env = json.loads(value_json)
        except ValueError as exc:
            raise EvidenceStoreError('malformed evidence JSON') from exc
        if not isinstance(env, dict):
            raise EvidenceStoreError('evidence payload must be an object')
        if type(env.get('v')) is not int or env['v'] != 1:
            raise EvidenceStoreError('unsupported evidence envelope version')
        seq = env.get('seq')
        if type(seq) is not int or seq < 1:
            raise EvidenceStoreError('invalid evidence sequence')
        ev = env.get('event')
        if not isinstance(ev, dict):
            raise EvidenceStoreError('missing evidence event object')
        ev_id = ev.get('id')
        if not (isinstance(ev_id, str) and ev_id == event_id):
            raise EvidenceStoreError('evidence event id mismatch')
        did = ev.get('delegationId')
        if not (isinstance(did, str) and did):
            raise EvidenceStoreError('evidence event missing delegationId')
        content = json.dumps(ev, sort_keys=True)
        if event_id in seen_ids:
            prev_seq, prev_content = seen_ids[event_id]
            if prev_seq != seq or prev_content != content:
                raise EvidenceStoreError('conflicting duplicate event id')
            continue
        if seq in seen_seqs:
            raise EvidenceStoreError('duplicate evidence sequence')
        seen_ids[event_id] = (seq, content)
        seen_seqs[seq] = event_id
        parsed.append((seq, ev))

    parsed.sort(key=lambda pair: pair[0])
    return [ev for _, ev in parsed if ev['delegationId'].lower().startswith(rid)]


def _merge_evidence_streams(jsonl_rows, sqlite_rows):
    """Preserve historical JSONL order followed by ascending-seq SQLite rows; reject conflicting duplicate IDs."""
    merged = []
    seen = {}
    for row in jsonl_rows:
        ev_id = _review_event_uuid(row.get('id')) if isinstance(row, dict) else None
        if ev_id is not None:
            content = json.dumps(row, sort_keys=True)
            if ev_id in seen:
                if seen[ev_id] != content:
                    raise EvidenceStoreError('conflicting duplicate event id')
                continue
            seen[ev_id] = content
        merged.append(row)
    for row in sqlite_rows:
        ev_id = _review_event_uuid(row.get('id')) if isinstance(row, dict) else None
        if ev_id is not None:
            content = json.dumps(row, sort_keys=True)
            if ev_id in seen:
                if seen[ev_id] != content:
                    raise EvidenceStoreError('conflicting duplicate event id')
                continue
            seen[ev_id] = content
        merged.append(row)
    return merged


def load_events(events_dir, rid, *, store_db=None):
    db = _resolve_store_db(store_db)
    recs = []
    for fn in sorted(glob.glob(os.path.join(events_dir, '*.jsonl'))):
        try:
            with open(fn, encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(d, dict) and isinstance(d.get('delegationId'), str) \
                            and d['delegationId'].lower().startswith(rid):
                        recs.append(d)
        except OSError:
            continue
    if db is None:
        return recs
    sqlite_rows = load_sqlite_events(db, rid)
    return _merge_evidence_streams(recs, sqlite_rows)


def _review_event_uuid(value):
    if isinstance(value, str) and UUID_RE.fullmatch(value):
        return value.lower()
    return None


def _select_review_events(events_dir, token_prefix, mirror_dir=None, *, drop_shadow=False, store_db=None):
    """Return (rows, from_mirror, error) using the gate's existing reader. drop_shadow (desktop fix only)
    also removes shadow rows from the primary events."""
    try:
        native_rows = load_events(events_dir, token_prefix, store_db=store_db)
    except EvidenceStoreError as exc:
        return [], False, 'evidence store error: ' + str(exc)
    if drop_shadow:
        native_rows = [row for row in native_rows if not _is_shadow(row)]
    try:
        if mirror_dir is None or not _dir_ok(mirror_dir):
            return native_rows, False, None
        mirror_rows = load_events(mirror_dir, token_prefix, store_db='')
    except OSError:
        return native_rows, False, None

    mirror_rows = [row for row in mirror_rows if not _is_shadow(row)]
    if not mirror_rows:
        return native_rows, False, None

    mirror_ids = {row["delegationId"].lower() for row in mirror_rows}
    if native_rows:
        native_ids = {
            row["delegationId"].lower() for row in native_rows if not _is_shadow(row)
        }
        if native_ids and len(native_ids | mirror_ids) > 1:
            return [], False, "review prefix matches conflicting delegation IDs"
        return native_rows, False, None

    if len(mirror_ids) != 1:
        return [], False, "review prefix matches conflicting mirror delegation IDs"
    if _review_event_uuid(next(iter(mirror_ids))) is None:
        return [], False, "mirrored review has an invalid delegation ID"

    unique_rows = []
    events_by_id = {}
    for row in mirror_rows:
        event_id = _review_event_uuid(row.get("id"))
        if event_id is not None:
            # JSON equality preserves distinctions such as true, 1, and 1.0.
            content = json.dumps(row, sort_keys=True)
            if event_id in events_by_id:
                if events_by_id[event_id] != content:
                    return [], False, "mirrored review has conflicting records for an event ID"
                continue
            events_by_id[event_id] = content
        unique_rows.append(row)
    for row in unique_rows:
        if row.get("type") == "attempt":
            number = row.get("attempt")
            if type(number) is not int or number < 1:
                return [], False, "mirrored review attempt is invalid"
    return unique_rows, True, None


def _mirror_review_link_error(rows, decision, attempt):
    """Check the mirror chain for the decision and attempt chosen by the gate."""
    job = decision.get("job")
    if (
        not _mirror_review_record(decision, "decision")
        or not isinstance(job, dict)
        or not (job.get("role") == "review" or str(job.get("workflow") or "").endswith("-review"))
    ):
        return "mirrored review requires a valid linked review decision"
    decision_id = _review_event_uuid(decision.get("id"))
    number = attempt.get("attempt")
    if (
        not _mirror_review_record(attempt, "attempt")
        or _review_event_uuid(attempt.get("decisionId")) != decision_id
        or attempt.get("status") != "completed"
        or attempt.get("class") != "finished"
        or not all(
            isinstance(attempt.get(field), str) for field in ("model", "profile", "provider")
        )
    ):
        return "mirrored review attempt is invalid or does not link to its decision"

    attempts = [
        row for row in rows if row.get("type") == "attempt" and row.get("attempt") == number
    ]
    if len(attempts) != 1:
        return "mirrored review has conflicting records for the selected attempt"

    subjects = [
        row for row in rows if row.get("type") == "review-subject" and row.get("attempt") == number
    ]
    if len(subjects) != 1:
        return "mirrored review requires one subject for the selected attempt"

    subject = subjects[0]
    if (
        not _mirror_review_record(subject, "review-subject")
        or type(subject.get("attempt")) is not int
        or subject.get("dirty") is not False
        or not all(
            isinstance(subject.get(field), str)
            and re.fullmatch(r"[0-9a-fA-F]{40}", subject[field])
            for field in ("head", "tree")
        )
    ):
        return "mirrored review subject is malformed or dirty"
    return None


def _mirror_review_record(row, event_type):
    return (
        row.get("type") == event_type
        and type(row.get("schema")) is int
        and row["schema"] == 1
        and _review_event_uuid(row.get("id")) is not None
    )

def resolve_review(rid, events_dir, writers, risky, sha=None, get=None, R=None, *, mirror_dir=None, drop_shadow=False, store_db=None):
    """Return (ok, text, covers)."""
    short = rid[:8]
    recs, from_mirror, error = _select_review_events(events_dir, rid.lower(), mirror_dir, drop_shadow=drop_shadow, store_db=store_db)
    if error:
        return False, safe(short) + ' ' + error, False
    ids = {r['delegationId'].lower() for r in recs}
    if not ids:
        return False, '%s unknown delegation' % safe(short), False
    if len(ids) > 1:
        return False, '%s ambiguous prefix' % short, False
    ok_dec = False
    for r in recs:
        job = r.get('job') if isinstance(r.get('job'), dict) else {}
        if r.get('type') == 'decision' and (job.get('role') == 'review' or
                                            str(job.get('workflow') or '').endswith('-review')):
            ok_dec = True
    if not ok_dec:
        return False, '%s not a review job' % short, False
    fin = [r for r in recs if r.get('type') == 'attempt' and r.get('status') == 'completed'
           and r.get('class') == 'finished']
    if not fin:
        return False, '%s no finished attempt' % short, False
    a = fin[-1]
    if from_mirror or drop_shadow:
        decision_id = _review_event_uuid(a.get('decisionId'))
        linked = [r for r in recs if r.get('type') == 'decision' and
                  decision_id is not None and _review_event_uuid(r.get('id')) == decision_id]
        if len(linked) != 1:
            return False, safe(short) + ' mirrored attempt has no unique linked decision', False
        error = _mirror_review_link_error(recs, linked[0], a)
        if error:
            return False, safe(short) + ' ' + error, False
    model, prof = a.get('model'), a.get('profile')
    model = model if isinstance(model, str) else None
    prof = prof if isinstance(prof, str) else None
    fam = family(a.get('provider'), model)
    head = '%s model=%s family=%s' % (safe(short), safe(model), fam)
    pat = r'flash|haiku|luna'
    if re.search(pat, model or '', re.I) or re.search(pat, prof or '', re.I):
        return False, head + ' flash class', False
    if fam == 'unknown':
        return False, head + ' unknown family', False
    if fam in writers:
        return False, head + ' same family', False
    if sha is None:
        return True, head, False
    subj = None
    for r in recs:
        if r.get('type') == 'review-subject' and r.get('attempt') == a.get('attempt') \
                and isinstance(a.get('attempt'), int) and not isinstance(a.get('attempt'), bool):
            subj = r
    kind, why = review_cover(subj, sha, get, R, a.get('attempt'))
    if kind == 'other':
        return False, head + ' ' + why, False
    if kind == 'none':
        return True, head + ' covers=none(%s)' % why, False
    return True, head + ' covers=' + kind, True


HEX40 = re.compile(r'[0-9a-f]{40}')
FILE_STATUSES = ('added', 'removed', 'modified', 'renamed', 'copied', 'changed', 'unchanged')
COMPARE_STATUSES = ('ahead', 'diverged', 'identical', 'behind')


def review_cover(subj, sha, get, R, att=None):
    """Return (kind, why): kind is head | merges-of-main | none | other."""
    if not isinstance(subj, dict):
        return 'none', 'subject unrecorded'
    h = subj.get('head')
    if subj.get('schema') != 1 or not (isinstance(h, str) and HEX40.fullmatch(h)) \
            or not isinstance(subj.get('dirty'), bool):
        return 'none', 'subject unrecorded'
    tr, at = subj.get('tree'), subj.get('attempt')
    if not (isinstance(tr, str) and HEX40.fullmatch(tr)) or not isn(at) or at < 1 or at != att:
        return 'none', 'subject unrecorded'
    if subj['dirty']:
        return 'none', 'reviewed a dirty checkout'
    if h == sha:
        return 'head', ''
    d = get('repos/%s/compare/%s...%s?per_page=1' % (R, h, sha))
    st = d.get('status') if isinstance(d, dict) else None
    if st == 'identical':
        return 'head', ''
    if st != 'ahead':
        return 'other', 'reviewed %s, not an ancestor of %s' % (h[:7], sha[:7])
    big = 'unverifiable compare'
    sc, sf, e1 = fetch_compare(get, R, 'main', sha)
    hc, hf, e2 = fetch_compare(get, R, 'main', h)
    if e1 or e2:
        return 'none', big
    hs = {c.get('sha') for c in hc}
    gained = [c for c in sc if c.get('sha') not in hs]
    for c in gained:
        p = c.get('parents')
        if not isinstance(p, list) or len(p) < 2:
            return 'none', 'own commits after the reviewed head need their own review'
    ks = lambda fs: {(x.get('filename'), x.get('status'), x.get('sha')) for x in fs}
    if ks(sf) != ks(hf):
        return 'none', 'a merge changed a reviewed file; review again'
    return 'merges-of-main', ''


def valid_branch(ref):
    if not (isinstance(ref, str) and ref and len(ref) <= 255) or ref == '@':
        return False
    if ref.startswith(('/', '.', '-')) or ref.endswith(('/', '.')):
        return False
    if '..' in ref or '//' in ref or '@{' in ref:
        return False
    if any(not s or s.startswith('.') or s.endswith('.lock') for s in ref.split('/')):
        return False
    return not any(ord(c) < 32 or ord(c) == 127 or c in ' ~^:?*[\\' for c in ref)


def pinned_compare_metadata(d, base, head):
    """Validate the metadata for a comparison of two exact commits."""
    mb = g(d, 'merge_base_commit', 'sha')
    ab, bb, total = d.get('ahead_by'), d.get('behind_by'), d.get('total_commits')
    if g(d, 'base_commit', 'sha') != base or not (isinstance(mb, str) and HEX40.fullmatch(mb)):
        return None
    if not all(isn(n) and n >= 0 for n in (ab, bb, total)) or total != ab:
        return None
    if base == head:
        expected = 'identical' if ab == bb == 0 and mb == head else None
    elif mb == base:
        expected = 'ahead' if ab > 0 and bb == 0 else None
    elif mb == head:
        expected = 'behind' if ab == 0 and bb > 0 else None
    else:
        expected = 'diverged' if ab > 0 and bb > 0 else None
    if expected is None or d.get('status') != expected:
        return None
    return mb, expected, ab, bb


def compare_graph_matches(commits, base, head, merge_base):
    """Check that the returned commits connect the head to the claimed default boundary."""
    parents = {c['sha']: [p['sha'] for p in c['parents']] for c in commits}
    if merge_base in parents:
        return False
    reached = set()
    pending = [head]
    while pending:
        sha = pending.pop()
        if sha not in reached:
            reached.add(sha)
            pending.extend(parents.get(sha, ()))
    return (merge_base in reached and reached.issuperset(parents)
            and (base in reached) == (base == merge_base))


def fetch_compare(get, R, base, head, cap=4, meta=None, first_page_files=False, *,
                  expected_commits=None, verify_graph=False):
    """Return (commits, files, err). Graph mode takes the commit count from verified pinned metadata."""
    bad = 'unverifiable compare'
    page_size = 100
    if expected_commits is not None:
        cap = (expected_commits + page_size - 1) // page_size
    commits, files, total = [], [], None
    shas, names = set(), set()
    graph_meta = None
    pg = 1
    while pg <= cap:
        d = get('repos/%s/compare/%s...%s?per_page=%d&page=%d' % (R, base, head, page_size, pg))
        if not isinstance(d, dict) or not isinstance(d.get('commits'), list):
            return None, None, bad
        if verify_graph:
            observed = pinned_compare_metadata(d, base, head)
            if observed is None or (pg > 1 and observed != graph_meta):
                return None, None, bad
            if pg == 1:
                graph_meta = observed
                expected_commits = d['total_commits']
                cap = max(1, (expected_commits + page_size - 1) // page_size)
        if expected_commits is not None:
            fs = []
        elif first_page_files and pg > 1:
            if 'files' in d:
                if not isinstance(d['files'], list) or d['files']:
                    return None, None, bad
            fs = []
        else:
            if not isinstance(d.get('files'), list):
                return None, None, bad
            fs = d['files']
        cs = d['commits']
        if meta is not None:
            if pg == 1:
                meta.update(d)
            elif first_page_files:
                for k in ('base_commit', 'merge_base_commit'):
                    if k in d:
                        s = g(d, k, 'sha')
                        if not (isinstance(s, str) and HEX40.fullmatch(s)):
                            return None, None, bad
                        if k in meta and g(meta, k, 'sha') != s:
                            return None, None, bad
                        meta.setdefault(k, d[k])
                for k in ('status', 'ahead_by', 'behind_by'):
                    if k in d:
                        if k in meta and (type(d[k]) is not type(meta[k]) or meta[k] != d[k]):
                            return None, None, bad
                        meta.setdefault(k, d[k])
        t = d.get('total_commits')
        if not isn(t) or t < 0 or (total is not None and t != total):
            return None, None, bad
        if expected_commits is not None:
            if t != expected_commits or len(cs) != min(page_size, expected_commits - len(commits)):
                return None, None, bad
            if 'ahead_by' in d and (not isn(d['ahead_by']) or d['ahead_by'] != t):
                return None, None, bad
            if 'base_commit' in d and g(d, 'base_commit', 'sha') != base:
                return None, None, bad
        elif t >= 250:
            return None, None, 'too large'
        total = t
        for c in cs:
            if not isinstance(c, dict) or not (isinstance(c.get('sha'), str) and HEX40.fullmatch(c['sha'])) \
                    or c['sha'] in shas or not isinstance(c.get('parents'), list) \
                    or not all(isinstance(x, dict) and isinstance(x.get('sha'), str) and HEX40.fullmatch(x['sha'])
                               for x in c['parents']):
                return None, None, bad
            shas.add(c['sha'])
        for x in fs:
            if not isinstance(x, dict) or not isinstance(x.get('filename'), str) or not x['filename'] \
                    or x.get('status') not in FILE_STATUSES or x['filename'] in names:
                return None, None, bad
            bs = x.get('sha')
            if not ((isinstance(bs, str) and HEX40.fullmatch(bs)) or (bs is None and x['status'] == 'removed')):
                return None, None, bad
            names.add(x['filename'])
        commits += cs
        files += fs
        if len(commits) > total:
            return None, None, bad
        if expected_commits is not None:
            if len(commits) == total:
                if base in shas or (total and commits[-1]['sha'] != head):
                    return None, None, bad
                if verify_graph and not compare_graph_matches(commits, base, head, graph_meta[0]):
                    return None, None, bad
                return commits, files, None
        elif first_page_files:
            if len(files) >= 300:
                return None, None, 'too large'
            if len(commits) == total:
                return commits, files, None
            if not cs:
                return None, None, bad
        elif len(commits) == total and len(fs) < 100:
            if len(files) >= 300:
                return None, None, 'too large'
            return commits, files, None
        pg += 1
    return None, None, bad


def track2_commits_to_check(get, R, default, default_enc, head, commits):
    shas = [c.get('sha') for c in commits]
    if (not all(isinstance(s, str) and HEX40.fullmatch(s) for s in shas)
            or len(set(shas)) != len(shas) or (shas and shas[-1] != head)):
        return None, 'unverifiable Track 2 PR commit SHAs'

    # The branches endpoint identifies a branch even if a tag or object has the same name.
    branch = get('repos/%s/branches/%s' % (R, default_enc))
    base = g(branch, 'commit', 'sha')
    if g(branch, 'name') != default or not (isinstance(base, str) and HEX40.fullmatch(base)):
        return None, 'unverifiable default branch head'

    outside, _, err = fetch_compare(get, R, base, head, verify_graph=True)
    if err:
        return None, 'default branch ' + err
    outside_parents = {c['sha']: [p['sha'] for p in c['parents']] for c in outside}
    checked = [c for c in commits if c['sha'] in outside_parents]
    for c in checked:
        if 'parents' in c:
            parents = c['parents']
            if not isinstance(parents, list) or [g(p, 'sha') for p in parents] != outside_parents[c['sha']]:
                return None, 'default branch compare contradicts PR commit parents'
    return checked, None


def g(d, *ks):
    for k in ks:
        d = d.get(k) if isinstance(d, dict) else None
    return d


def fetch_pages(get, base, key, cap=10):
    items, total, ids = [], None, set()
    for pg in range(1, cap + 1):
        d = get('%s&page=%d' % (base, pg))
        if not isinstance(d, dict):
            return None, str(d) if isinstance(d, GhError) else 'bad data'
        chunk = d.get(key)
        t = d.get('total_count')
        if not isinstance(chunk, list) or not all(isinstance(x, dict) for x in chunk) or not isn(t) or t < 0:
            return None, 'bad data'
        if total is not None and t != total:
            return None, 'total_count changed'
        total = t
        for x in chunk:
            if not isn(x.get('id')) or x['id'] <= 0 or x['id'] in ids:
                return None, 'bad data'
            ids.add(x['id'])
        items += chunk
        if len(items) > total:
            return None, 'bad data: more items than total_count'
        if len(items) == total:
            return items, None
        if not chunk:
            break
    return None, 'incomplete: %d of %s after %d pages' % (len(items), total, pg)


def keep_hits(paths):
    return [p for p in paths if p.startswith('.github/') or any(k in p.lower() for k in KEEP)]


def entry_paths(f):
    return [f['filename']] + ([f['previous_filename']] if f.get('previous_filename') else [])


def files_shape(files):
    if not isinstance(files, list) or not all(isinstance(f, dict) for f in files):
        return 'unverifiable files shape'
    for f in files:
        fn, pf = f.get('filename'), f.get('previous_filename')
        if not isinstance(fn, str) or not fn or not (pf is None or (isinstance(pf, str) and pf)):
            return 'unverifiable files shape'
        if not all(isn(f.get(k)) and f[k] >= 0 for k in ('additions', 'deletions')):
            return 'unverifiable files shape'
    return None


def run_tool(argv, timeout, cwd):
    p = subprocess.run(argv, shell=False, cwd=cwd, timeout=timeout, capture_output=True, text=True)
    return p.returncode, p.stdout


def check_verify(R, SHA, runner, release_root):
    """check i: run-checks verify for console and service. Returns (status, detail)."""
    if R not in VERIFY_REPOS:
        return 'PASS', 'not required for %s' % R
    try:
        with open(os.path.join(release_root, 'current.json')) as fh:
            rid = json.load(fh).get('release')
    except Exception:
        rid = None
    if not (isinstance(rid, str) and re.fullmatch(r'[0-9a-f]{16}', rid)):
        return 'FAIL', 'unknown release'
    tool = os.path.join(release_root, rid, 'bin', 'run-checks.py')
    if not os.path.isfile(tool):
        return 'FAIL', 'run-checks not in release %s' % rid
    argv = ['python3', '-I', '-B', tool, 'verify', '--repo', R, '--sha', SHA]
    try:
        code, stdout = runner(argv, 120, '/')
    except subprocess.TimeoutExpired:
        return 'FAIL', 'verify timeout (120s)'
    except Exception:
        return 'FAIL', 'verify could not run'
    verdict = reason = None
    try:
        o = json.loads(stdout)
        if isinstance(o, dict):
            verdict, reason = o.get('verdict'), o.get('reason')
    except Exception:
        pass
    shown = 'verdict %s reason %s' % (safe(verdict), ' '.join(safe(w) for w in str(reason).split())[:160] if reason is not None else 'none')
    if code == 0:
        if verdict == 'PASS':
            return 'PASS', shown
        return 'FAIL', 'verify exit 0 without PASS verdict'
    if code == 1:
        return 'FAIL', 'verify FAIL; ' + shown
    if code == 2:
        return 'FAIL', 'verify MISSING (run: run-checks run --repo %s --sha %s)' % (R, SHA)
    return 'FAIL', 'verify error exit %s' % (code if isinstance(code, int) else 'unknown')


AUTH_CUTOFF = datetime.datetime(2026, 12, 1, 12, 0, 0)
DEFAULT_DESKTOP_EVENTS = os.path.expanduser('~/.local/state/merge-gate/router/desktop-events')
DESKTOP_ENV = 'MERGE_GATE_DESKTOP_EVENTS'
DEFAULT_LANE_LEDGER = os.path.expanduser('~/.local/state/merge-gate/lane-ledger.md')
EXC_TOKENS = ('few-lines', 'browser', 'live-step', 'credentials', 'deadline-fix', 'docs-only')
UUID_RE = re.compile(r'[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}')
LANE_RE = re.compile(r'[0-9]{3}-[a-z0-9]+(?:-[a-z0-9]+)*')
UTC_RE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z')
WB_ANY = re.compile(r'\s*written\s+by\s*:', re.I)
EXC_RE = re.compile(r'Written by: lead, exception: (' + '|'.join(EXC_TOKENS) + r')(?:\s*(?:--|[-–—:;])\s+(\S.*))?')
LEAD_PURE_DEL_RE = re.compile(
    r'Written by: lead,[ \t]+([^\s()][^()\r\n]*?)[ \t]*\(([^()\r\n]*\S[^()\r\n]*)\)'
)
LEAD_PURE_DEL_BLOCKED_RE = re.compile(r'(?:exception\b|router\b|external\s+lane\b)', re.I)
PURE_DELETION_DATA_MAX_ADDED = 20
COUNT_DATA_JSON_RE = re.compile(
    r'(?:^|/)capture-subset\.json$'
    r'|(?:^|/)(?:[^/]*[-_.])?(?:manifest|count|counts|census|inventory)(?:[-_.][^/]*)?\.json$'
)
OWNER_WORD_RE = re.compile(r'Written by: lead, exception: owner-word -- (TICKET-[1-9][0-9]{0,6}) ([0-9]{4}-[0-9]{2}-[0-9]{2})')


def owner_word_granted(issue, date, repo, pr, body, exceptions_path):
    if repo != 'example-org/harness' or not re.fullmatch(r'[1-9][0-9]*', str(pr)):
        return False
    if _extract_declarations(body, unfenced_lines, exceptions_path) != [('valid', 'owner-exception ' + issue)]:
        return False

    def matches_record(line):
        _, timestamp, _, answer_scope = line.split(' | ', 3)
        scope = re.fullmatch(r'approval \(verbatim\): "[^"]+" \| scope: (\S.*)', answer_scope)
        return (timestamp[:10] == date and scope is not None and
                re.match(r'harness PR #' + re.escape(str(pr)) + r'\D', scope.group(1)) is not None)

    return owner_exception_granted(issue, exceptions_path, matches_record)


LIST_MARK_RE = re.compile(r'[-+*]|[0-9]{1,9}[.)]')


def _fence_prefix(ln):
    """Split leading block containers off ln: ([(kind, width)], content_start)."""
    containers = []
    i, n = 0, len(ln)
    while i < n:
        j = i
        while j < n and ln[j] == ' ' and j - i < 3:
            j += 1
        if j < n and ln[j] == '>':
            containers.append(('quote', 0))
            i = j + 1
            if i < n and ln[i] == ' ':
                i += 1
            continue
        m = LIST_MARK_RE.match(ln, j)
        if m:
            k = m.end()
            spaces = 0
            while k < n and ln[k] == ' ' and spaces < 4:
                k += 1
                spaces += 1
            if spaces or k == n:
                containers.append(('list', k - i))
                i = k
                continue
        break
    return containers, i


def _open_fence(ln):
    """Return fence state if ln opens a fenced code block, else None."""
    containers, i = _fence_prefix(ln)
    n = len(ln)
    k = i
    while k < n and ln[k] == ' ' and k - i < 3:
        k += 1
    m = re.match(r'(`{3,}|~{3,})(.*)', ln[k:])
    if not m or (m.group(1)[0] == '`' and '`' in m.group(2)):
        return None
    return {'char': m.group(1)[0], 'len': len(m.group(1)),
            'col': k, 'containers': containers}


def _close_fence(ln, fence):
    """True if ln closes fence, honouring the containers the opener sat in."""
    n = len(ln)
    i = 0
    for kind, width in fence['containers']:
        if kind == 'quote':
            j = i
            while j < n and ln[j] == ' ' and j - i < 3:
                j += 1
            if j >= n or ln[j] != '>':
                return False
            i = j + 1
            if i < n and ln[i] == ' ':
                i += 1
        else:
            j = i
            while j < n and ln[j] == ' ' and j - i < width:
                j += 1
            if j - i < width:
                return False
            i = j
    j = i
    while j < n and ln[j] == ' ':
        j += 1
    limit = fence['col'] + 3 if fence['containers'] else 3
    if j > limit:
        return False
    m = re.fullmatch(r'(`{3,}|~{3,})[ \t]*', ln[j:])
    return bool(m) and m.group(1)[0] == fence['char'] and len(m.group(1)) >= fence['len']


def unfenced_lines(body):
    """Yield lines outside fenced code blocks."""
    fence = None  # opener state while inside a code block
    for ln in body.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        if fence:
            if _close_fence(ln, fence):
                fence = None
            continue
        fence = _open_fence(ln)
        if fence:
            continue
        yield ln


def written_by_lines(body):
    """Candidate selector lines outside fenced code blocks."""
    return [ln.rstrip() for ln in unfenced_lines(body) if WB_ANY.match(ln)]


TRACK2_RE = re.compile(r'track2/[A-Za-z0-9][A-Za-z0-9._-]*')


def track_lines(body):
    """Track 1/Track 2 markers on unfenced lines (the same parsing check k uses)."""
    if not isinstance(body, str):
        return []
    out = []
    for line in unfenced_lines(body):
        track, suffix = line[:7], line[7:]
        if track in ('Track 1', 'Track 2') and (
                not suffix or suffix[0] == ' ' or unicodedata.category(suffix[0]).startswith('P')):
            out.append(track)
    return out


# k blocks the merge (CHECK k, counted in RESULT); False restores the advisory NOTE k line.
K_BLOCKING = True
# Root-cause rule: bug fixes must address the root cause rather than add patches.
ROOT_CAUSE_CUTOFF = '2026-12-15T13:00:00Z'
# Search-before-build: PRs adding a non-test file or >150 non-test lines need "Exists already: ...".
EXISTS_ALREADY_REPOS = ('example-org/service', 'example-org/console', 'example-org/harness')
EXISTS_ALREADY_LINE_THRESHOLD = 150
_EXISTS_ALREADY_PLACEHOLDER_RE = re.compile(r'(?i)(?:n/?a\.?|none\.?|tbd\.?|unknown\.?|-+)')
# Failure-table-before-code: PRs adding >150 non-test lines
# to stateful code require "Failure table: <path.md>" pointing to a Markdown file at PR head
# with a table of >=3 data rows. Set to install timestamp UTC when installed; PRs opened earlier
# are exempt.
FAILURE_TABLE_CUTOFF = '2026-12-21T08:02:34Z'
FAILURE_TABLE_LINE_THRESHOLD = 150
FAILURE_TABLE_MIN_ROWS = 3
FAILURE_TABLE_MAX_BYTES = 256 * 1024
FAILURE_TABLE_STATEFUL_PATTERNS = {
    'example-org/harness': (
        r'^(?:lib|src)/(?:.*/)?[^/]*(?:broker|store|ledger|admission|quota|billing)[^/]*\.(?:mjs|js|ts|py)$',
        r'^deploy/(?:.*/)?[^/]*(?:billing|release)[^/]*$',
    ),
    'example-org/console': (
        r'^(?:lib|src)/(?:.*/)?[^/]*(?:broker|store|ledger|admission|quota|billing)[^/]*\.(?:mjs|js|ts|py)$',
        r'^deploy/(?:.*/)?[^/]*(?:billing|release)[^/]*$',
    ),
    'example-org/service': (
        r'^(?:lib|src)/(?:.*/)?[^/]*(?:broker|store|ledger|admission|quota|billing)[^/]*\.(?:mjs|js|ts|py)$',
        r'^deploy/(?:.*/)?[^/]*(?:billing|release)[^/]*$',
    ),
}
_FAILURE_TABLE_SEP_RE = re.compile(r'^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$')
_FAILURE_TABLE_PLACEHOLDER_RE = re.compile(r'(?i)(?:n/?a\.?|none\.?|tbd\.?|unknown\.?|-+)')


def needs_exists_already(files):
    """Return (needed, reason) for the search-before-build PR-body line.

    Fails closed (returns None, reason) when file metadata is missing or malformed.
    """
    if files is None or not isinstance(files, list):
        return None, 'PR file list unverifiable for Exists already check'
    added_nontest_files = 0
    added_nontest_lines = 0
    for f in files:
        if not isinstance(f, dict):
            return None, 'invalid PR file entry for Exists already check'
        name = f.get('filename')
        if not isinstance(name, str) or not name:
            return None, 'missing filename in PR file entry for Exists already check'
        if is_test(name):
            continue
        status = f.get('status')
        adds = f.get('additions')
        if not isinstance(status, str) or not status:
            return None, 'missing status for non-test file in Exists already check'
        if not isn(adds) or adds < 0:
            return None, 'missing additions for non-test file in Exists already check'
        if status == 'added':
            added_nontest_files += 1
        added_nontest_lines += adds
    if added_nontest_files > 0:
        return True, 'adds %d non-test file(s)' % added_nontest_files
    if added_nontest_lines > EXISTS_ALREADY_LINE_THRESHOLD:
        return True, 'adds %d non-test lines (>%d)' % (added_nontest_lines, EXISTS_ALREADY_LINE_THRESHOLD)
    return False, ''


def is_stateful_code_path(repo, path):
    if not isinstance(repo, str) or not isinstance(path, str) or not path:
        return False
    low = path.lower()
    if is_test(path) or is_doc(path) or low.startswith('archive/'):
        return False
    pats = FAILURE_TABLE_STATEFUL_PATTERNS.get(repo.casefold(), ())
    return any(re.search(pat, path) for pat in pats)


def needs_failure_table(repo, files):
    """Return (needed, reason) for the failure-table-before-code rule.

    Fails closed (returns None, reason) when file metadata is missing or malformed.
    Deletion-only PRs and PRs adding <= 150 lines to stateful code return (False, '').
    """
    if repo.casefold() not in FAILURE_TABLE_STATEFUL_PATTERNS:
        return False, ''
    if files is None or not isinstance(files, list):
        return None, 'PR file list unverifiable for Failure table check'
    added_stateful = 0
    for f in files:
        if not isinstance(f, dict):
            return None, 'invalid PR file entry for Failure table check'
        name = f.get('filename')
        if not isinstance(name, str) or not name:
            return None, 'missing filename in PR file entry for Failure table check'
        if not is_stateful_code_path(repo, name):
            continue
        status = f.get('status')
        adds = f.get('additions')
        if not isinstance(status, str) or not status:
            return None, 'missing status for stateful file in Failure table check'
        if not isn(adds) or adds < 0:
            return None, 'missing additions for stateful file in Failure table check'
        added_stateful += adds
    if added_stateful > FAILURE_TABLE_LINE_THRESHOLD:
        return True, 'adds %d stateful lines (>%d)' % (added_stateful, FAILURE_TABLE_LINE_THRESHOLD)
    return False, ''


def _valid_failure_table_path(raw):
    if not isinstance(raw, str):
        return False
    if not raw or _FAILURE_TABLE_PLACEHOLDER_RE.fullmatch(raw):
        return False
    if raw.startswith('/') or '\\' in raw or '://' in raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return False
    if not raw.lower().endswith('.md'):
        return False
    parts = raw.split('/')
    return all(part not in ('', '.', '..') for part in parts)


def _markdown_table_max_rows(text):
    """Return max data-row count of any Markdown table outside fenced code blocks."""
    if not isinstance(text, str):
        return 0
    lines = list(unfenced_lines(text))
    best = 0
    i = 0
    while i + 1 < len(lines):
        if '|' in lines[i] and _FAILURE_TABLE_SEP_RE.fullmatch(lines[i + 1]):
            header_cells = [c.strip() for c in lines[i].strip().strip('|').split('|')]
            if len(header_cells) >= 2 and any(header_cells):
                rows = 0
                j = i + 2
                while j < len(lines) and lines[j].strip() and '|' in lines[j]:
                    cells = [c.strip() for c in lines[j].strip().strip('|').split('|')]
                    if any(cells) and not _FAILURE_TABLE_SEP_RE.fullmatch(lines[j]):
                        rows += 1
                    j += 1
                if rows > best:
                    best = rows
                i = j
                continue
        i += 1
    return best


def _verify_failure_table_file(get, repo, head_sha, path):
    import base64
    from urllib.parse import quote
    if get is None or not isinstance(head_sha, str) or not head_sha:
        return 'Failure table unverifiable: missing head sha or contents reader'
    if not _valid_failure_table_path(path):
        return 'Failure table must name a single repo-relative .md file'
    quoted = quote(path, safe='/')
    obj = get('repos/%s/contents/%s?ref=%s' % (repo, quoted, quote(head_sha, safe='')))
    if isinstance(obj, GhError) or not isinstance(obj, dict):
        return 'Failure table %s not readable at head %s' % (path, head_sha[:8])
    if obj.get('type') != 'file' or obj.get('encoding') != 'base64':
        return 'Failure table %s is not a readable base64 file at head %s' % (path, head_sha[:8])
    size = obj.get('size')
    if isn(size) and size > FAILURE_TABLE_MAX_BYTES:
        return 'Failure table %s exceeds %d byte limit' % (path, FAILURE_TABLE_MAX_BYTES)
    content = obj.get('content')
    if not isinstance(content, str) or not content.strip():
        return 'Failure table %s is empty at head %s' % (path, head_sha[:8])
    try:
        raw = base64.b64decode(content.encode('ascii'), validate=False)
        if len(raw) > FAILURE_TABLE_MAX_BYTES:
            return 'Failure table %s exceeds %d byte limit' % (path, FAILURE_TABLE_MAX_BYTES)
        text = raw.decode('utf-8')
    except (ValueError, UnicodeDecodeError):
        return 'Failure table %s could not be decoded as UTF-8' % path
    rows = _markdown_table_max_rows(text)
    if rows < FAILURE_TABLE_MIN_ROWS:
        return 'Failure table %s has %d table row(s), need >=%d' % (path, rows, FAILURE_TABLE_MIN_ROWS)
    return None


def check_body_lines(pull, repo, files=None, *, get=None, head_sha=None):
    try:
        body, base = pull['body'], pull['base']['ref']
        if body is not None and not isinstance(body, str):
            return 'skipped: PR body is not text'
        if not isinstance(base, str) or not base or not isinstance(repo, str) or not repo:
            return 'skipped: missing or invalid base ref or repo'
        lines = list(unfenced_lines(body or ''))
        warnings = []
        if sum(bool(re.fullmatch(r'Part of TICKET-[0-9]+ *', line)) for line in lines) != 1:
            warnings.append('expected exactly one Part of TICKET-<digits> line')
        if any(re.match(r'(?i)^(fixes|closes|resolves|fix|close|resolve)\s+TICKET-[0-9]+', line) for line in lines):
            warnings.append('use Part of, never Fixes/Closes')

        tracks = track_lines(body)
        if len(tracks) != 1:
            warnings.append('expected exactly one Track 1 or Track 2 line')
        if 'Track 2' in tracks and base == 'main' and repo.casefold() in EXISTS_ALREADY_REPOS:
            warnings.append('Track 2 merges into its integration branch, not main')
        if str(pull.get('created_at') or '') >= ROOT_CAUSE_CUTOFF and re.search(
                r'(?i)\b(fix(es|ed)?|bug|hotfix|regression|defect)\b', str(pull.get('title') or '')):
            rc = [line[len('Root cause:'):].strip() for line in lines if line.startswith('Root cause:')]
            if len(rc) != 1 or len(rc[0]) < 20 or re.match(r'(?i)(unknown|not found|n/?a|tbd|none)\b', rc[0]):
                warnings.append('a bug fix needs exactly one "Root cause: <the cause this change removes>" line')
        if repo.casefold() in EXISTS_ALREADY_REPOS and files is not None:
            needed, reason = needs_exists_already(files)
            if needed is None:
                warnings.append('skipped: ' + reason)
            elif needed:
                ea = [line[len('Exists already:'):].strip() for line in lines if line.startswith('Exists already:')]
                if len(ea) != 1 or not ea[0] or _EXISTS_ALREADY_PLACEHOLDER_RE.fullmatch(ea[0]):
                    warnings.append('PR %s: needs exactly one non-empty "Exists already: <searched / found / lacks>" line (not empty or "n/a")' % reason)
        elif repo.casefold() in EXISTS_ALREADY_REPOS and pull.get('_require_files_for_exists_already'):
            warnings.append('skipped: PR file list unverifiable for Exists already check')
        if repo.casefold() in FAILURE_TABLE_STATEFUL_PATTERNS:
            ft_created = pull.get('created_at')
            if not (isinstance(ft_created, str) and UTC_RE.fullmatch(ft_created)):
                warnings.append('skipped: unverifiable created_at for Failure table check')
            elif ft_created >= FAILURE_TABLE_CUTOFF:
                ft_needed, ft_reason = needs_failure_table(repo, files)
                if ft_needed is None:
                    warnings.append('skipped: ' + ft_reason)
                elif ft_needed:
                    ft_lines = [line[len('Failure table:'):].strip() for line in lines if line.startswith('Failure table:')]
                    if len(ft_lines) != 1 or not _valid_failure_table_path(ft_lines[0]):
                        warnings.append('PR %s: needs exactly one "Failure table: <path.md>" line naming a repo-relative Markdown file' % ft_reason)
                    else:
                        ft_err = _verify_failure_table_file(get, repo, head_sha or g(pull, 'head', 'sha'), ft_lines[0])
                        if ft_err:
                            warnings.append(ft_err)
        return '; '.join(warnings) if warnings else 'PASS PR body lines'
    except Exception as exc:
        return 'skipped: invalid PR data (%s)' % type(exc).__name__


def _is_shadow(r):
    job = r.get('job') if isinstance(r.get('job'), dict) else {}
    return r.get('arm') == 'shadow' or r.get('dryRun') is True or job.get('dryRun') is True \
        or r.get('shadow') is True or job.get('shadow') is True or r.get('mode') == 'shadow' \
        or job.get('mode') == 'shadow' or r.get('production') is False


def _dir_ok(d):
    return bool(d) and os.path.isdir(d) and os.access(d, os.R_OK | os.X_OK)


_TERMINAL_ATTEMPT_STATUSES = ('failed', 'timeout', 'cancelled')
_CANONICAL_FOREMAN_EXECUTIONS = ('measured', 'deadline', 'external')


def _nonempty_str(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


def _parse_event_millis(value):
    # Positive Unix milliseconds through 9999-12-31T23:59:59.999Z.
    return value if isn(value) and 0 < value <= 253_402_300_799_999 else None


def _has_valid_attempt_clocks(att):
    started = _parse_event_millis(att.get('startedAt'))
    ended = _parse_event_millis(att.get('endedAt'))
    att_ts = _parse_event_millis(att.get('ts'))
    if started is None or ended is None or att_ts is None or started > ended or att_ts != ended:
        return None
    if 'foremanExecution' in att:
        clocks = att.get('clocks')
        if (not isinstance(clocks, dict) or clocks.keys() != {'routingMs', 'spawnMs', 'executionMs'}
                or any(not isn(ms) or not 0 <= ms < 2**53 for ms in clocks.values())):
            return None
        # An external failure can precede a retry, but cannot prove execution.
        if att['foremanExecution'] != 'external':
            elapsed = att.get('elapsedMs')
            if (not isn(elapsed) or elapsed != ended - started
                    or not 0 < clocks['executionMs'] <= elapsed):
                return None
    return started, ended


def _is_proven_terminal_attempt_signature(att):
    if att.get('sideEffectsPossible') is not True:
        return False
    exec_started = att.get('executionStarted')
    if 'executionStarted' in att:
        if (exec_started is not True or att.get('era') == '0.x'
                or att.get('backend') not in ('worker-cli', 'external-foreman')):
            return False
    status = att.get('status')
    cls = att.get('class')
    err_code = att.get('errorCode')
    abort_reason = att.get('abortReason')
    if abort_reason is not None and not _nonempty_str(abort_reason):
        return False
    foreman_exec = att.get('foremanExecution')
    if (status == 'cancelled' and cls == 'aborted' and err_code == 'ABORTED'
            and abort_reason == 'job-deadline' and exec_started is True
            and foreman_exec in (None, 'measured', 'deadline')):
        return True
    if (status == 'failed' and cls == 'blocked' and err_code == 'WORKER_BLOCKED'
            and abort_reason is None and foreman_exec in (None, 'measured')):
        return True
    if (status in ('timeout', 'failed') and cls == 'deadline' and err_code == 'TIMEOUT'
            and abort_reason in (None, 'job-deadline') and foreman_exec in (None, 'measured', 'deadline')):
        return True
    if (status == 'failed' and cls == 'crash' and err_code == 'WORKER_FAILED'
            and abort_reason in (None, 'job-deadline') and foreman_exec == 'deadline'):
        return True
    return False


def _has_proven_terminal_write(uid, recs, prod):
    """Strict canonical schema-1 check for started timeout or WORKER_BLOCKED write attempts."""
    if not (isinstance(uid, str) and UUID_RE.fullmatch(uid)):
        return False
    uid_low = uid.lower()
    if any(r.get('dryRun') is True or (isinstance(r.get('job'), dict) and r['job'].get('dryRun') is True)
           for r in recs):
        return False
    unique_prod = []
    seen_by_id = {}
    seen_without_id = set()
    for r in prod:
        if not isinstance(r.get('type'), str):
            return False
        if r['type'] in ('decision', 'attempt'):
            for evidence in (r, r.get('job')):
                if isinstance(evidence, dict) and (
                        'benchmark' in evidence or evidence.get('evidenceSource', 'live') != 'live'):
                    return False
        if 'dryRun' in r and r['dryRun'] is not False:
            return False
        if isinstance(r.get('job'), dict) and 'dryRun' in r['job'] and r['job']['dryRun'] is not False:
            return False
        canonical = json.dumps(r, sort_keys=True)
        if 'id' in r:
            eid = r['id']
            if not _nonempty_str(eid):
                return False
            key = eid.lower() if UUID_RE.fullmatch(eid) else eid
            if key == uid_low:
                return False
            if key in seen_by_id:
                if seen_by_id[key] != canonical:
                    return False
                continue
            seen_by_id[key] = canonical
        else:
            if canonical in seen_without_id:
                continue
            seen_without_id.add(canonical)
        unique_prod.append(r)

    decs = [r for r in unique_prod if r['type'] == 'decision']
    if len(decs) != 1:
        return False
    dec = decs[0]
    dec_id = dec.get('id')
    if (type(dec.get('schema')) is not int or dec['schema'] != 1
            or _review_event_uuid(dec_id) is None
            or dec.get('mode') != 'v1'
            or dec.get('arm') != 'v1'):
        return False
    job = dec.get('job')
    if not isinstance(job, dict) or job.get('mode') != 'write' or not _nonempty_str(job.get('role')):
        return False
    sel = dec.get('selected')
    if not isinstance(sel, dict) or sel.get('executor') != 'worker':
        return False
    if 'rung' in sel and (not isn(sel['rung']) or sel['rung'] < 1):
        return False
    if 'rung' in dec and (not isn(dec['rung']) or dec['rung'] < 1):
        return False
    if 'rung' not in sel and 'rung' not in dec:
        return False
    if 'rung' in sel and 'rung' in dec and sel['rung'] != dec['rung']:
        return False
    dec_ts = _parse_event_millis(dec.get('ts'))
    if dec_ts is None:
        return False
    if 'createdAt' in dec:
        created = _parse_event_millis(dec['createdAt'])
        if created is None:
            return False
        dec_ts = max(dec_ts, created)

    for r in unique_prod:
        if r['type'] not in ('decision', 'attempt'):
            if r.get('decisionId') is not None and r['decisionId'] != dec_id:
                return False

    atts = [r for r in unique_prod if r['type'] == 'attempt']
    if not atts:
        return False
    by_num = {}
    for a in atts:
        if (type(a.get('schema')) is not int or a['schema'] != 1
                or _review_event_uuid(a.get('id')) is None
                or a.get('delegationId') != dec.get('delegationId')
                or a.get('decisionId') != dec_id
                or not isn(a.get('attempt')) or a['attempt'] < 1
                or a['attempt'] in by_num
                or a.get('arm') != 'production'
                or a.get('executor') != 'worker'
                or not _nonempty_str(a.get('role'))
                or a['role'] != job['role']
                or a.get('sideEffectsPossible') is not True):
            return False
        if 'rung' in a and (not isn(a['rung']) or a['rung'] < 1):
            return False
        if 'job' in a:
            ajob = a['job']
            if (not isinstance(ajob, dict)
                    or ('mode' in ajob and ajob['mode'] != 'write')
                    or ('role' in ajob and ajob['role'] != job['role'])):
                return False
        if 'backend' in a and a['backend'] is not None and not _nonempty_str(a['backend']):
            return False
        if 'foremanExecution' in a:
            if (a['foremanExecution'] not in _CANONICAL_FOREMAN_EXECUTIONS
                    or a.get('backend') != 'external-foreman'):
                return False
        clocks = _has_valid_attempt_clocks(a)
        if clocks is None:
            return False
        started, ended = clocks
        # Router decisions can be logged after start. The attempt is stamped at end.
        if dec_ts > ended:
            return False
        by_num[a['attempt']] = (a, started, ended)

    ordered = [by_num[n] for n in sorted(by_num)]
    for i in range(len(ordered) - 1):
        prev_a, _, prev_ended = ordered[i]
        _, next_started, _ = ordered[i + 1]
        if prev_ended > next_started or prev_a.get('status') not in _TERMINAL_ATTEMPT_STATUSES:
            return False
    return _is_proven_terminal_attempt_signature(ordered[-1][0])


def _delegation_proof(events_dir, uid, *, store_db=None):
    """Classify one full delegation id in one events directory, separating new terminal proofs."""
    try:
        rows = load_events(events_dir, uid, store_db=store_db)
    except EvidenceStoreError:
        return 'store-error'
    recs = [r for r in rows if r['delegationId'].lower() == uid]
    if not recs:
        return 'none'
    prod = [r for r in recs if not _is_shadow(r)]
    if not prod:
        return 'shadow-only'
    decs = [r for r in prod if r.get('type') == 'decision']
    modes = [(r.get('job') or {}).get('mode') if isinstance(r.get('job'), dict) else None for r in decs]
    if not decs or not all(isinstance(m, str) for m in modes):
        return 'malformed'
    if any(m != 'write' for m in modes):
        return 'read-only'
    if any(r.get('type') == 'attempt' and r.get('status') == 'completed' and r.get('class') == 'finished'
           for r in prod):
        return 'write'
    if _has_proven_terminal_write(uid, recs, prod):
        return 'write-terminal'
    return 'incomplete'


def delegation_state(events_dir, uid, *, store_db=None):
    """Classify one full delegation id in one events directory."""
    st = _delegation_proof(events_dir, uid, store_db=store_db)
    return 'write' if st == 'write-terminal' else st


def auth_router(spec, events_dir, desktop_dir, *, store_db=None):
    parts = [p.strip() for p in spec.split(',')]
    if not parts or not all(UUID_RE.fullmatch(p) for p in parts):
        return 'FAIL', 'router job id is not a full UUID list'
    ids = [p.lower() for p in parts]
    if len(set(ids)) != len(ids):
        return 'FAIL', 'duplicate router job id'
    native_db = _resolve_store_db(store_db)
    dirs = [events_dir] + ([desktop_dir] if _dir_ok(desktop_dir) else [])
    mirror = len(dirs) == 2
    unverified, bad_ = 0, []
    for uid in ids:
        sts = [_delegation_proof(d, uid, store_db=(store_db if d == events_dir else '')) for d in dirs if _dir_ok(d) or (d == events_dir and native_db is not None)]
        real = [s for s in sts if s != 'none']
        if real and (all(s == 'write' for s in real) or real == ['write-terminal']):
            continue
        if real:
            if all(s in ('write', 'write-terminal') for s in real):
                bad_.append('%s conflicting hosts' % uid[:8])
            else:
                real = [s for s in real if s not in ('write', 'write-terminal')] or real
                bad_.append('%s %s' % (uid[:8], real[0]))
        elif mirror:
            bad_.append('%s absent' % uid[:8])
        else:
            unverified += 1
    if bad_:
        return 'FAIL', 'router job not proven write: ' + ', '.join(bad_)
    if unverified:
        return 'PASS', 'router job %d id(s) well-formed, %d not verified here' % (len(ids), unverified)
    return 'PASS', 'router job write verified for %d id(s)' % len(ids)


def auth_exception(token, files):
    if token not in ('few-lines', 'docs-only'):
        return 'PASS', 'lead exception %s (owner reviews later)' % token
    if not files:
        return 'FAIL', 'exception %s: unverifiable changed-file evidence' % token
    for f in files:
        pf = f.get('previous_filename')
        if f.get('status') == 'renamed' and not (isinstance(pf, str) and pf):
            return 'FAIL', 'exception %s: renamed file without previous_filename' % token
    if token == 'docs-only':
        nd = [p for f in files for p in entry_paths(f) if not is_doc(p)]
        if nd:
            return 'FAIL', 'exception docs-only: non-doc path ' + listpaths(nd)
        return 'PASS', 'lead exception docs-only'
    total = sum(f['additions'] + f['deletions'] for f in files)
    main_ = [f for f in files if not all(is_test(p) or is_doc(p) for p in entry_paths(f))]
    if total > 30 or len(main_) > 1:
        return 'FAIL', 'exception few-lines: lines=%d files outside tests/docs=%d' % (total, len(main_))
    return 'PASS', 'lead exception few-lines lines=%d' % total


def _is_count_data_json(path):
    return isinstance(path, str) and bool(COUNT_DATA_JSON_RE.search(path.lower()))


def auth_pure_deletion(files):
    """Rule: lead may open a pure-deletion PR without router authorship.
    Zero added lines in any code/test/doc/other file; added lines allowed only in existing
    count-data JSON files (manifests, capture-subset counts) and at most 20 in total; at
    least one file removed or line deleted. Fail closed on any missing/malformed evidence."""
    if not isinstance(files, list) or not files:
        return 'FAIL', 'pure deletion: unverifiable changed-file evidence'
    added_data = 0
    deleted_files = 0
    total_deletions = 0
    for f in files:
        if not isinstance(f, dict):
            return 'FAIL', 'pure deletion: unverifiable changed-file evidence'
        fn = f.get('filename')
        st = f.get('status')
        adds = f.get('additions')
        dels = f.get('deletions')
        pf = f.get('previous_filename')
        if (not isinstance(fn, str) or not fn
                or not isinstance(st, str) or st not in ('removed', 'modified', 'renamed')
                or not (isn(adds) and adds >= 0 and isn(dels) and dels >= 0)
                or not (pf is None or (isinstance(pf, str) and pf))):
            if st == 'added' and isinstance(fn, str) and fn:
                return 'FAIL', 'pure deletion: added file not allowed: ' + fn
            return 'FAIL', 'pure deletion: unverifiable changed-file evidence'
        if st == 'renamed' and not (isinstance(pf, str) and pf):
            return 'FAIL', 'pure deletion: renamed file without previous_filename'
        if adds > 0:
            if st == 'removed':
                return 'FAIL', 'pure deletion: removed file cannot have added lines: ' + fn
            bad_paths = [p for p in entry_paths(f) if not _is_count_data_json(p)]
            if bad_paths:
                return 'FAIL', 'pure deletion: added lines not allowed in %s (+%d)' % (bad_paths[0], adds)
            added_data += adds
        if st == 'removed':
            deleted_files += 1
        total_deletions += dels
    if added_data > PURE_DELETION_DATA_MAX_ADDED:
        return 'FAIL', 'pure deletion: %d added lines in count-data json exceeds cap %d' % (
            added_data, PURE_DELETION_DATA_MAX_ADDED)
    if deleted_files == 0 and total_deletions == 0:
        return 'FAIL', 'pure deletion: no file deleted and no lines removed'
    return 'PASS', 'pure deletion'


def auth_lane(lane, ledger):
    if not LANE_RE.fullmatch(lane):
        return 'FAIL', 'malformed external lane name'
    claim = done = False
    try:
        with open(ledger, encoding='utf-8', errors='replace') as fh:
            for ln in fh:
                ln = ln.rstrip('\r\n')
                m = re.fullmatch(r'CLAIM (\S+) (\S+)(?:\s.*)?', ln)
                if m and UTC_RE.fullmatch(m.group(1)) and m.group(2) == lane:
                    claim = True
                m = re.fullmatch(r'DONE (\S+) ([^\s:]+):.*', ln)
                if m and UTC_RE.fullmatch(m.group(1)) and m.group(2) == lane:
                    done = True
    except OSError:
        return 'FAIL', 'external lane ledger unreadable'
    if claim and done:
        return 'PASS', 'external lane %s has CLAIM and DONE rows' % lane
    return 'FAIL', 'external lane %s missing %s row' % (lane, 'DONE' if claim else 'CLAIM' if done else 'CLAIM/DONE')


def router_writer_families(body, events_dir, desktop_dir, *, store_db=None):
    """Families of the finished attempts of the 'Written by: router job(s)' ids, from the primary events and the
    mirror when present. None: no router claim (caller attestation applies). (error, None) on any gap."""
    lines = written_by_lines(body) if isinstance(body, str) else []
    m = re.fullmatch(r'Written by: router jobs? (\S(?:.*\S)?)', lines[0]) if len(lines) == 1 else None
    if not m:
        return None
    ids = [p.strip().lower() for p in m.group(1).split(',')]
    if not all(UUID_RE.fullmatch(i) for i in ids):
        return 'router writer ids malformed', None
    fams = set()
    native_db = _resolve_store_db(store_db)
    for uid in ids:
        found = False
        for d in [events_dir] + ([desktop_dir] if _dir_ok(desktop_dir) else []):
            if d == events_dir and not _dir_ok(d) and native_db is None:
                continue
            d_db = store_db if d == events_dir else ''
            # Same production proof as auth_router (_delegation_proof): shadow rows never count, and a
            # terminal write counts through its proven terminal attempt. Any other proof state fails closed.
            st = _delegation_proof(d, uid, store_db=d_db)
            if st == 'none':
                continue
            if st not in ('write', 'write-terminal'):
                return 'router writer %s is not proven write (%s)' % (uid[:8], st), None
            try:
                ev_rows = load_events(d, uid, store_db=d_db)
            except EvidenceStoreError:
                return 'router writer %s is not proven write (store-error)' % uid[:8], None
            prod = [r for r in ev_rows
                    if r['delegationId'].lower() == uid and not _is_shadow(r) and r.get('type') == 'attempt']
            if st == 'write':
                prod = [r for r in prod if r.get('status') == 'completed' and r.get('class') == 'finished']
            else:
                nums = [r['attempt'] for r in prod if isn(r.get('attempt'))]
                prod = [r for r in prod if nums and r.get('attempt') == max(nums)]
            for r in prod:
                fam = family(r.get('provider'), r.get('model'))
                if fam == 'unknown':
                    return 'router writer %s has unknown family' % uid[:8], None
                fams.add(fam)
                found = True
        if not found:
            return 'router writer %s has no finished attempt evidence' % uid[:8], None
    return None, fams


def check_authorship(pull, files, events_dir, desktop_dir, ledger, *, repo=None, pr=None, exceptions_path=None, store_db=None):
    """check j: strict 'Written by:' claim for PRs created at or after the cutoff. files: authoritative entries or None."""
    if not isinstance(pull, dict):
        return 'FAIL', 'unverifiable pull data'
    ca = pull.get('created_at')
    if not (isinstance(ca, str) and UTC_RE.fullmatch(ca)):
        return 'FAIL', 'unverifiable created_at'
    try:
        t = datetime.datetime.strptime(ca, '%Y-%m-%dT%H:%M:%SZ')
    except ValueError:
        return 'FAIL', 'unverifiable created_at'
    if t < AUTH_CUTOFF:
        return 'PASS', 'opened before the rule'
    body = pull.get('body')
    if not isinstance(body, str):
        return 'FAIL', 'missing or invalid body'
    lines = written_by_lines(body)
    if len(lines) != 1:
        return 'FAIL', ('no Written by line' if not lines else 'multiple Written by lines')
    ln = lines[0]
    m = EXC_RE.fullmatch(ln)
    if m:
        return auth_exception(m.group(1), files)
    m = LEAD_PURE_DEL_RE.fullmatch(ln)
    if m and not LEAD_PURE_DEL_BLOCKED_RE.match(m.group(1)):
        return auth_pure_deletion(files)
    m = OWNER_WORD_RE.fullmatch(ln)
    if m and owner_word_granted(m.group(1), m.group(2), repo, pr, body, exceptions_path):
        return 'PASS', 'owner-word exception granted'
    m = re.fullmatch(r'Written by: router jobs? (\S(?:.*\S)?)', ln)
    if m:
        return auth_router(m.group(1), events_dir, desktop_dir, store_db=store_db)
    m = re.fullmatch(r'Written by: external lane (\S+)', ln)
    if m:
        return auth_lane(m.group(1), ledger)
    return 'FAIL', 'malformed Written by line'


MAX_BEHIND = 30
INFRA_DIRS = ('.github/', '.githooks/', 'scripts/', 'tests/helpers/', 'tests/fixtures/')
INFRA_NAMES = ('package.json', 'package-lock.json', 'npm-shrinkwrap.json', 'pnpm-lock.yaml', 'bun.lockb',
               'go.mod', 'go.sum', 'go.work', 'cargo.toml', 'pyproject.toml', 'setup.py', 'setup.cfg', 'pipfile',
               'gemfile', 'composer.json', 'tsconfig.json', 'deno.json', 'dockerfile', 'makefile', 'gnumakefile',
               '.nvmrc', '.node-version', '.python-version', '.tool-versions')


def is_infra(p):
    low = p.lower()
    base = low.rsplit('/', 1)[-1]
    # Lockfiles by name (yarn.lock, poetry.lock, uv.lock, Cargo.lock, ...), not any name containing "lock".
    return low.startswith(INFRA_DIRS) or base in INFRA_NAMES or base.endswith('.lock') \
        or (base.startswith('requirements') and base.endswith('.txt'))


def side_paths(files):
    """Every name of every entry; None when a previous_filename is present but not a non-empty string."""
    out = []
    for x in files:
        pf = x.get('previous_filename')
        if ('previous_filename' in x or x.get('status') == 'renamed') and not (isinstance(pf, str) and pf):
            return None
        out += entry_paths(x)
    return out


def compare_changed_files(get, R, tsha, SHA, cmp_=None):
    """Changed-file evidence from a verifiably complete compare of exact target commit tsha to exact head SHA."""
    cm = {}
    ccs, cfs, err = fetch_compare(get, R, tsha, SHA, meta=cm, first_page_files=True)
    if err:
        return None, 'target compare ' + err
    st, ab, bb = cm.get('status'), cm.get('ahead_by'), cm.get('behind_by')
    mb = g(cm, 'merge_base_commit', 'sha')
    if 'base_commit' in cm and g(cm, 'base_commit', 'sha') != tsha:
        return None, 'unverifiable target compare base_commit'
    if not (isinstance(mb, str) and HEX40.fullmatch(mb)):
        return None, 'unverifiable target compare merge_base_commit'
    if st not in COMPARE_STATUSES or not isn(ab) or ab < 0 or not isn(bb) or bb < 0:
        return None, 'unverifiable target compare metadata'
    if ab != len(ccs):
        return None, 'contradictory target compare ahead_by'
    if st == 'identical' and not (ab == 0 and bb == 0 and mb == tsha == SHA and not cfs):
        return None, 'contradictory target compare status'
    if st == 'behind' and not (ab == 0 and bb > 0 and mb == SHA and tsha != SHA and not cfs):
        return None, 'contradictory target compare status'
    if st == 'ahead' and not (ab > 0 and bb == 0 and mb == tsha and tsha != SHA):
        return None, 'contradictory target compare status'
    if st == 'diverged' and not (ab > 0 and bb > 0 and mb != tsha and mb != SHA and tsha != SHA):
        return None, 'contradictory target compare status'
    if ab > 0 and ccs[-1]['sha'] != SHA:
        return None, 'contradictory target compare head commit'
    if isinstance(cmp_, dict):
        if 'base_commit' in cmp_ and g(cmp_, 'base_commit', 'sha') != tsha:
            return None, 'target compare contradicts branch compare base_commit'
        if 'merge_base_commit' in cmp_ and g(cmp_, 'merge_base_commit', 'sha') != mb:
            return None, 'target compare contradicts branch compare merge_base_commit'
        if 'status' in cmp_ and cmp_.get('status') != st:
            return None, 'target compare contradicts branch compare status'
        if 'ahead_by' in cmp_ and (not isn(cmp_.get('ahead_by')) or cmp_['ahead_by'] != ab):
            return None, 'target compare contradicts branch compare ahead_by'
        if 'behind_by' in cmp_ and (not isn(cmp_.get('behind_by')) or cmp_['behind_by'] != bb):
            return None, 'target compare contradicts branch compare behind_by'
    se = files_shape(cfs)
    if se:
        return None, se
    if side_paths(cfs) is None:
        return None, 'unverifiable previous_filename'
    return cfs, None


def check_behind(get, R, default, SHA, cmp_, bb, msha):
    """check b when the PR is behind main. msha is main's head only when check h found it green."""
    if not (type(bb) is int and 1 <= bb <= MAX_BEHIND):
        return 'FAIL', 'behind_by=%s' % num(bb)
    if cmp_.get('status') != 'diverged':
        return 'FAIL', 'behind_by=%d but compare status is not diverged' % bb
    mb = g(cmp_, 'merge_base_commit', 'sha')
    if not (isinstance(mb, str) and HEX40.fullmatch(mb)):
        return 'FAIL', 'behind_by=%d, unverifiable merge base' % bb
    if msha is None:
        return 'FAIL', 'behind_by=%d and main is not verified green (see CHECK h)' % bb
    moved = 'behind_by=%d, main moved; run again' % bb
    mm, pm = {}, {}
    mcs, mfs, err = fetch_compare(get, R, mb, msha, meta=mm)
    if err:
        return 'FAIL', 'behind_by=%d, main side %s' % (bb, err)
    if len(mcs) != bb:
        return 'FAIL', 'behind_by=%d contradicts %d main commits since the merge base' % (bb, len(mcs))
    # Explicit, typed metadata only: a missing field is never filled in, and main's side must be strictly ahead.
    if g(mm, 'merge_base_commit', 'sha') != mb or mm.get('status') != 'ahead' \
            or type(mm.get('behind_by')) is not int or mm['behind_by'] != 0 \
            or type(mm.get('ahead_by')) is not int or mm['ahead_by'] != bb:
        return 'FAIL', moved
    pcs, pfs, err = fetch_compare(get, R, msha, SHA, meta=pm)
    if err:
        return 'FAIL', 'behind_by=%d, PR side %s' % (bb, err)
    if g(pm, 'merge_base_commit', 'sha') != mb or pm.get('status') != 'diverged' \
            or type(pm.get('behind_by')) is not int or pm['behind_by'] != bb \
            or type(pm.get('ahead_by')) is not int or pm['ahead_by'] != len(pcs):
        return 'FAIL', moved
    mp, pp = side_paths(mfs), side_paths(pfs)
    if mp is None or pp is None:
        return 'FAIL', 'behind_by=%d, unverifiable previous_filename' % bb
    infra = [p for p in mp if is_infra(p)]
    if infra:
        return 'FAIL', 'main changed shared infrastructure: ' + listpaths(infra)
    pf_ = {p.casefold() for p in pp}
    shared = sorted({p for p in mp if p.casefold() in pf_})
    if shared:
        return 'FAIL', 'behind_by=%d, shared with main: %s' % (bb, listpaths(shared))
    return 'PASS', 'behind_by=%d, no shared file with main (%d main files, %d PR files)' % (bb, len(mfs), len(pfs))


def _receipt_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('duplicate receipt field')
    return fields


def _check_harness_main_jobs(mine, get, repo):
    """Verify every job in HARNESS_REQUIRED_MAIN_JOBS passed on main push runs.
    Non-blocking jobs in HARNESS_NONBLOCKING_MAIN_JOBS emit warning lines on failure or in-progress status.
    Returns (state, detail, warnings, red_run_ids) where state is 'pass', 'pending', or 'fail'.
    Fails closed on missing required jobs (once completed), API errors, unknown pending/failing jobs,
    or a completed non-success run conclusion not explained by a non-blocking job failure."""
    warnings = []
    red_ids = []
    pending = False
    req_set = set(HARNESS_REQUIRED_MAIN_JOBS)
    nb_set = set(HARNESS_NONBLOCKING_MAIN_JOBS)
    for r in mine:
        rid = r.get('id')
        run_done = r.get('status') == 'completed'
        jl, jerr = fetch_pages(get, 'repos/%s/actions/runs/%s/jobs?per_page=100' % (repo, rid), 'jobs')
        if jerr:
            if not run_done:
                pending = True
                continue
            if r.get('conclusion') != 'success':
                red_ids.append(rid)
            return 'fail', 'run %s jobs unverifiable (%s)' % (rid, jerr), warnings, red_ids
        by_name = {}
        for j in jl:
            if not isinstance(j, dict) or not isinstance(j.get('name'), str) or not isinstance(j.get('status'), str):
                return 'fail', 'run %s has malformed job record' % rid, warnings, []
            by_name.setdefault(j['name'], []).append(j)
        missing = [name for name in HARNESS_REQUIRED_MAIN_JOBS if name not in by_name]
        if missing:
            if not run_done:
                pending = True
                continue
            return 'fail', 'run %s missing required job(s): %s' % (rid, ', '.join(missing)), warnings, []
        for name in HARNESS_REQUIRED_MAIN_JOBS:
            not_done = [j for j in by_name[name] if j.get('status') != 'completed']
            bad = [j for j in by_name[name] if j.get('status') == 'completed' and j.get('conclusion') != 'success']
            if bad:
                concs = ', '.join(safe(j.get('conclusion')) for j in bad)
                red_ids.append(rid)
                return 'fail', 'run %s required job %s not success (%s) url %s' % (
                    rid, jname(name), concs, safe(r.get('html_url'))), warnings, red_ids
            if not_done:
                pending = True
        nb_failed_here = False
        for name, jobs in sorted(by_name.items()):
            if name in req_set:
                continue
            if name in nb_set:
                not_done = [j for j in jobs if j.get('status') != 'completed']
                bad = [j for j in jobs if j.get('status') == 'completed' and j.get('conclusion') not in ('success', 'skipped')]
                if bad:
                    nb_failed_here = True
                    concs = ', '.join(safe(j.get('conclusion')) for j in bad)
                    warnings.append('non-blocking job %s %s (run %s)' % (jname(name), concs, rid))
                elif not_done:
                    sts = ', '.join(safe(j.get('status')) for j in not_done)
                    warnings.append('non-blocking job %s %s (run %s)' % (jname(name), sts, rid))
            else:
                not_done = [j for j in jobs if j.get('status') != 'completed']
                bad = [j for j in jobs if j.get('status') == 'completed' and j.get('conclusion') not in ('success', 'skipped')]
                if bad:
                    concs = ', '.join(safe(j.get('conclusion')) for j in bad)
                    red_ids.append(rid)
                    return 'fail', 'run %s unexpected job %s not success (%s)' % (rid, jname(name), concs), warnings, red_ids
                if not_done:
                    pending = True
        if run_done and r.get('conclusion') != 'success' and not nb_failed_here:
            red_ids.append(rid)
            return 'fail', 'run %s %s url %s' % (
                rid, safe(r.get('conclusion')), safe(r.get('html_url'))), warnings, red_ids
    if pending:
        return 'pending', '', warnings, []
    return 'pass', '', warnings, []


def _harness_receipt_passes(kind, head, base=None):
    return _harness_receipt_state(kind, head, base) == 'pass'


def _harness_receipt_state(kind, head, base=None):
    """'pass', 'fail' (a fully valid receipt that explicitly says fail) or 'invalid' (anything unverifiable)."""
    if not (isinstance(head, str) and HEX40.fullmatch(head)):
        return 'invalid'
    if kind == 'pr' and not (isinstance(base, str) and HEX40.fullmatch(base)):
        return 'invalid'
    try:
        uid = os.getuid()
        directory = os.path.join(pwd.getpwuid(uid).pw_dir, '.cache/merge-gate/checks', kind)
        if not os.path.isabs(directory) or '..' in directory.split('/'):
            return 'invalid'
        path = os.path.join(os.path.normpath(directory), head + '.json')
        fd = _open_resolved_hook(os.fsencode(path), private_uid=uid)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                    or info.st_mode & 0o077 or not info.st_mode & stat.S_IRUSR):
                return 'invalid'
            limit = 1024 * 1024
            raw = stream.read(limit + 1)
        if (len(raw) > limit or not raw.startswith(b'{') or not raw.endswith(b'}\n')
                or raw.count(b'\n') != 1 or b'\r' in raw):
            return 'invalid'
        record = json.loads(raw.decode('utf-8'), object_pairs_hook=_receipt_fields)
        fields = {'v', 'kind', 'head', 'status', 'seconds', 'finishedAt'}
        fields.update({'full'} if kind == 'main' else {'base', 'mapped', 'smoke', 'unmapped'})
        if not isinstance(record, dict) or record.keys() != fields:
            return 'invalid'
        seconds, finished = record.get('seconds'), record.get('finishedAt')
        if not (type(record.get('v')) is int and record['v'] == 1
                and record.get('kind') == kind and record.get('head') == head
                and record.get('status') in ('pass', 'fail')
                and type(seconds) in (int, float) and seconds >= 0 and math.isfinite(seconds)
                and isinstance(finished, str)
                and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
                                 r'(?:\.[0-9]+)?(?:Z|\+00:00)', finished)):
            return 'invalid'
        datetime.datetime.fromisoformat(finished.replace('Z', '+00:00'))
        if kind == 'main':
            valid = record.get('full') is True
        else:
            unmapped = record.get('unmapped')
            valid = (record.get('base') == base and record.get('mapped') is True and record.get('smoke') is True
                     and isinstance(unmapped, list)
                     and all(isinstance(p, str) and '\x00' not in p
                             and all(part not in ('', '.', '..') for part in p.split('/')) for p in unmapped))
        return record['status'] if valid else 'invalid'
    except (OSError, ValueError, KeyError, OverflowError, RecursionError):
        return 'invalid'


def main(argv=None, gh=gh_json, events_dir=DEFAULT_EVENTS, runner=run_tool, release_root=DEFAULT_RELEASES,
         desktop_dir=None, lane_ledger=DEFAULT_LANE_LEDGER, *, freeze_marker=None, freeze_exceptions=None, store_db=None):
    argv = sys.argv[1:] if argv is None else argv
    if desktop_dir is None:  # '' disables the mirror
        desktop_dir = os.environ.get(DESKTOP_ENV) or DEFAULT_DESKTOP_EVENTS
    try:
        a = parse(argv)
    except Usage as e:
        print('RESULT FAIL usage %s' % e)
        return 3
    try:
        return check(a, gh, events_dir, runner, release_root, desktop_dir, lane_ledger,
                     freeze_marker=freeze_marker, freeze_exceptions=freeze_exceptions, store_db=store_db)
    except Exception:
        print('RESULT FAIL internal')
        return 1


def check(a, gh, events_dir, runner=run_tool, release_root=DEFAULT_RELEASES, desktop_dir='',
          lane_ledger=DEFAULT_LANE_LEDGER, *, freeze_marker=None, freeze_exceptions=None, store_db=None):
    R, N, SHA = a.repo, a.pr, a.sha
    desktop_fix = a.desktop_red_main_fix
    res = {}
    uncovering = False

    def out(k, st, detail):
        res[k] = st
        print('CHECK %s %s %s' % (k, st, detail))

    def get(path, paginate=False):
        try:
            return gh(path, paginate) if paginate else gh(path)
        except GhError as e:
            return GhError(str(e))
        except Exception:
            return GhError('gh call failed')

    def bad(x, kind=dict):
        if isinstance(x, GhError):
            return 'api: ' + str(x)
        if not isinstance(x, kind):
            return 'unverifiable bad data'
        return None

    repo = get('repos/%s' % R)
    pull = get('repos/%s/pulls/%s' % (R, N))
    marker = FREEZE_MARKER if freeze_marker is None else freeze_marker
    freeze = evaluate_freeze_policy(marker, g(pull, 'base', 'ref'), g(pull, 'body'),
                                    unfenced_line_filter=unfenced_lines, exceptions_path=freeze_exceptions)
    if freeze.active:
        out('l', 'PASS' if freeze.allowed else 'FAIL', freeze.reason)
        if not freeze.allowed:
            print('RESULT FAIL l' + freeze.suffix)
            return 1
    pc = g(pull, 'commits')
    compare_err = None
    if isn(pc) and pc > 250:
        pull_base, pull_head = g(pull, 'base', 'sha'), g(pull, 'head', 'sha')
        commits = None
        if not (isinstance(pull_base, str) and HEX40.fullmatch(pull_base)):
            compare_err = 'unverifiable pull base sha'
        elif not (isinstance(pull_head, str) and HEX40.fullmatch(pull_head) and pull_head == SHA):
            compare_err = 'unverifiable pull head sha'
        else:
            commits, _, compare_err = fetch_compare(get, R, pull_base, SHA, expected_commits=pc)
    else:
        commits = get('repos/%s/pulls/%s/commits?per_page=100' % (R, N), True)
    default = repo.get('default_branch') if isinstance(repo, dict) else None
    default_ok = valid_branch(default)
    default_enc = urllib.parse.quote(default, safe='') if default_ok else None
    # Target branch for the PR's own diff (check b and the stale-base/file evidence): the default
    # branch today; a track2/<name> base whose body has exactly one Track 2 line compares against it.
    base_ref = g(pull, 'base', 'ref') if isinstance(pull, dict) else None
    tracks = track_lines(pull.get('body')) if isinstance(pull, dict) else []
    track2 = False
    target = default
    if default_ok and base_ref == default:
        target = default
    elif default_ok and isinstance(base_ref, str) and TRACK2_RE.fullmatch(base_ref) and tracks == ['Track 2']:
        target = base_ref
        track2 = True
    target_ok = valid_branch(target)
    target_enc = urllib.parse.quote(target, safe='') if target_ok else None
    cmp_ = get('repos/%s/compare/%s...%s' % (R, target_enc, SHA)) \
        if target_ok else GhError('no default branch')
    runs = get('repos/%s/commits/%s/check-runs?per_page=100' % (R, SHA))
    status = get('repos/%s/commits/%s/status' % (R, SHA))

    # a
    e = bad(repo) or bad(pull) or (None if default_ok else 'unverifiable default branch')
    if e:
        out('a', 'FAIL', e)
    else:
        bad_f = []
        if pull.get('state') != 'open':
            bad_f.append('state')
        if g(pull, 'head', 'sha') != SHA:
            bad_f.append('head.sha')
        if base_ref != default:
            if isinstance(base_ref, str) and TRACK2_RE.fullmatch(base_ref):
                if tracks != ['Track 2']:
                    bad_f.append('base.ref (track2 base %s needs exactly one Track 2 line in the body)'
                                 % safe(base_ref))
            else:
                bad_f.append('base.ref (%s is not the default branch and not a Track 2 base)' % safe(base_ref))
        if pull.get('mergeable_state') != 'clean':
            bad_f.append('mergeable_state')
        if not (g(pull, 'head', 'repo', 'full_name') == g(pull, 'base', 'repo', 'full_name') == R):
            bad_f.append('head/base repo')
        out('a', 'FAIL' if bad_f else 'PASS', ('bad fields: ' + ', '.join(bad_f)) if bad_f else 'open clean same-repo')
        if track2 and not bad_f:
            print('NOTE a Track 2 base %s: checks b and e compare against it' % safe(target))

    res['b'] = 'PENDING'  # keeps b's place in RESULT; evaluated after h, which it reuses

    # c
    e = compare_err or bad(commits, list) or bad(pull)
    if not e and not all(isinstance(c, dict) for c in commits):
        e = 'unverifiable commits shape'
    if not e and (not isn(pc) or len(commits) != pc):
        e = 'unverifiable commits=%d pull.commits=%s' % (len(commits), num(pc))
    checked = commits
    counts = ''
    if not e and track2 and target_ok and res['a'] == 'PASS':
        checked, e = track2_commits_to_check(get, R, default, default_enc, SHA, commits)
        if not e:
            counts = ' (on default: %d, checked: %d)' % (len(commits) - len(checked), len(checked))
    if e:
        out('c', 'FAIL', e)
    else:
        n = len(commits)
        emails = [(g(c, 'commit', 'author', 'email'), g(c, 'commit', 'committer', 'email')) for c in checked]
        if not all(isinstance(x, str) and isinstance(y, str) for x, y in emails):
            out('c', 'FAIL', 'unverifiable commit email missing commits=%d' % n)
        else:
            au = all(x.endswith('@users.noreply.local') for x, _ in emails)
            co = all(y.endswith('@users.noreply.local') or y == 'noreply@github.com' for _, y in emails)
            out('c', 'PASS' if au and co else 'FAIL',
                'authors_noreply=%s committers_ok=%s commits=%d%s' % (au, co, n, counts))

    # d
    harness = R.casefold() == HARNESS_REPO.casefold()
    receipt_main = receipt_base = None
    if harness:
        receipt_main = g(get('repos/%s/commits/main' % R), 'sha')
    e = bad(runs) or bad(status)
    if e:
        out('d', 'FAIL', e)
    else:
        cr = runs.get('check_runs')
        tc = runs.get('total_count')
        st = status.get('state')
        if not isinstance(cr, list) or not isn(tc) or tc != len(cr) or \
                not all(isinstance(r, dict) and isinstance(r.get('name'), str) and isinstance(r.get('status'), str)
                        and (r.get('conclusion') is None or isinstance(r.get('conclusion'), str)) for r in cr):
            out('d', 'FAIL', 'unverifiable total_count=%s runs=%s' % (num(tc), len(cr) if isinstance(cr, list) else '?'))
        elif st not in ('success', 'pending', 'failure', 'error') or not isn(status.get('total_count')) \
                or status['total_count'] < 0 or not isinstance(status.get('statuses'), list) \
                or len(status['statuses']) != status['total_count']:
            out('d', 'FAIL', 'unverifiable combined status')
        else:
            probs = []
            skipped = []
            if not cr:
                probs.append('no check runs')
            for r in cr:
                if r['status'] != 'completed' or r.get('conclusion') not in ('success', 'skipped', 'neutral'):
                    probs.append('%s status=%s conclusion=%s' % (safe(r['name']), safe(r['status']),
                                                                 safe(r.get('conclusion'))))
                if r.get('conclusion') == 'skipped':
                    skipped.append('%s not run on PRs' % safe(r['name']))
            if st == 'pending' and status['total_count'] != 0:
                probs.append('combined status=pending')
            if st in ('failure', 'error'):
                probs.append('combined status=%s' % st)
            if harness and not probs:
                if isinstance(receipt_main, str) and HEX40.fullmatch(receipt_main):
                    comparison = {}
                    _, _, err = fetch_compare(get, R, receipt_main, SHA, meta=comparison, verify_graph=True)
                    if err is None:
                        receipt_base = g(comparison, 'merge_base_commit', 'sha')
                if desktop_fix and (receipt_base is None or receipt_base != receipt_main):
                    probs.append('desktop red fix: PR must contain exactly current main (receipt base != main)')
                elif not _harness_receipt_passes('pr', SHA, receipt_base):
                    probs.append('exact-head PR smoke and changed-file test receipt unavailable or invalid')
                else:
                    print('NOTE d exact-head PR smoke and changed-file tests passed')
            detail = '; '.join(probs) if probs else 'runs=%d status=%s' % (len(cr), st)
            out('d', 'FAIL' if probs else 'PASS', detail + ''.join('; ' + s for s in skipped))
            if skipped and not harness:
                print('NOTE d skipped jobs are not test evidence; the evidence is the lead\'s full suite on head %s'
                      % SHA)

    # changed paths
    paths = None
    ev_files = None
    fe = bad(pull)
    unver = None
    stale_base = False
    stale_note = None
    pinned_tsha = None
    if not fe:
        base_ref = g(pull, 'base', 'ref')
        base_sha = g(pull, 'base', 'sha')
        if target_ok and base_ref == target:
            tc_ = get('repos/%s/commits/%s' % (R, target_enc))
            ts = tc_.get('sha') if isinstance(tc_, dict) else None
            tsha = ts if isinstance(ts, str) and HEX40.fullmatch(ts) else None
            if not (isinstance(base_sha, str) and HEX40.fullmatch(base_sha)):
                fe = 'unverifiable pull base sha'
            elif tsha is None:
                fe = bad(tc_) or 'unverifiable target head'
            elif base_sha != tsha:
                stale_base = True
                pinned_tsha = tsha
                ev_files, fe = compare_changed_files(get, R, tsha, SHA, cmp_)
                if not fe:
                    stale_note = 'NOTE e pull base %s differs from target %s; using compare %s...%s (%d files)' % (
                        base_sha[:7], tsha[:7], tsha[:7], SHA[:7], len(ev_files))
    if not fe and not stale_base:
        files = get('repos/%s/pulls/%s/files?per_page=100' % (R, N), True)
        fe = bad(files, list) or files_shape(files)
        if not fe:
            ev_files = files
            ch = pull.get('changed_files')
            if not isn(ch) or len(files) != ch or ch > 3000:
                unver = 'unverifiable files=%d changed_files=%s' % (len(files), num(ch))
    if not fe:
        paths = [p for f in ev_files for p in entry_paths(f)]
    nd_entries = [f for f in (ev_files if paths is not None else []) if not all(doc_kind(p) for p in entry_paths(f))]
    nondoc = [p for f in nd_entries for p in entry_paths(f)]

    # e
    if bad(repo):
        out('e', 'FAIL', bad(repo))
    elif fe:
        out('e', 'FAIL', fe)
    elif unver:
        out('e', 'FAIL', unver)
    else:
        low = R.lower()
        if repo.get('private') is not True:
            out('e', 'PARENT', 'repo not private')
        elif R == 'example-org/service':
            out('e', 'PASS', 'lead merges its own service change')
        elif any(b in low for b in BAD_NAMES):
            out('e', 'PARENT', 'restricted repo name')
        elif R == 'example-org/harness':
            out('e', 'PASS', 'harness repo')
        elif R == 'example-org/console':
            outside = [p for p in paths if not p.startswith('dashboard/')]
            out('e', 'PASS',
                ('lead merges its own console change: ' + listpaths(outside)) if outside else 'all under dashboard/')
        elif nondoc:
            out('e', 'PARENT', 'non-doc in private repo: ' + listpaths(nondoc))
        elif any(doc_kind(p) == 'root-unlisted' for p in paths):
            out('e', 'PARENT', 'root doc not in allowlist: ' + listpaths([p for p in paths if doc_kind(p) == 'root-unlisted']))
        else:
            out('e', 'PASS', 'private repo, docs only')
    if stale_note:
        print(stale_note)

    # f
    if paths is None:
        out('f', 'FAIL', fe)
    else:
        hits = keep_hits(paths)
        out('f', 'PASS', ('keep-list, counts as risky for g: ' + listpaths(hits)) if hits else 'none')

    # g
    if paths is None:
        out('g', 'FAIL', fe)
    else:
        risky_p = [p for p in nondoc if any(k in p.lower() for k in RISK)]
        risky_p += [p for p in keep_hits(paths) if p not in risky_p]
        total = 0
        for f in nd_entries:
            ps = entry_paths(f)
            if not all(is_test(p) for p in ps) and not all(is_ui(p) for p in ps):
                total += f['additions'] + f['deletions']
        risky = bool(risky_p) or total > 300 or bool(desktop_fix)
        if not risky:
            why = 'not risky lines=%d' % total
        else:
            if risky_p:
                reason = listpaths(risky_p)
            elif total > 300:
                reason = 'size'
            else:
                reason = 'desktop-red-main-fix'
            why = 'risky(%s lines=%d)' % (reason, total)
        lines = []
        ok = True
        if risky and not a.review:
            ok = False
            lines.append('review required')
        if risky and not a.writer_family:
            ok = False
            lines.append('writer family required')
        revs = []
        covered = False
        for rid in a.review:
            rok, txt, cov = resolve_review(rid, events_dir, a.writer_family, risky, SHA, get, R,
                                           mirror_dir=desktop_dir, drop_shadow=bool(desktop_fix), store_db=store_db)
            revs.append('review ' + txt + (' PASS' if rok else ' FAIL'))
            ok = ok and rok
            covered = covered or (rok and cov)
            if not cov:
                uncovering = True
        if risky and a.review and not covered:
            ok = False
            lines.append('no review covers %s' % SHA[:7])
        if desktop_fix:
            rw = router_writer_families(pull.get('body') if isinstance(pull, dict) else None, events_dir, desktop_dir, store_db=store_db)
            if rw is None:
                ok = False
                lines.append('desktop fix requires a verifiable Written by: router job(s) writer')
            elif a.writer_family:
                err, fams = rw
                if err or not fams <= set(a.writer_family):
                    ok = False
                    lines.append('writer family disagrees with router evidence: ' + (err or
                                 'evidence %s not all in --writer-family' % ','.join(sorted(fams))))
        detail = why + ('; ' + '; '.join(lines) if lines else '') + ('; ' + '; '.join(revs) if revs else '')
        out('g', 'PASS' if ok else 'FAIL', detail)
    if uncovering:
        print('NOTE g a named review covers nothing of %s: it may be an earlier round; '
              'see covers= in CHECK g' % SHA[:7])
    if a.writer_family:
        print('NOTE g writer families are the lead\'s claim and are not verified'
              + ('' if not desktop_fix else ' (desktop fix: only a verified router-job writer is accepted and cross-checked; other claims never qualify)'))

    # h: red main stops merges, except the declared fix. Judge by main's CURRENT head sha.
    h_green = False
    desktop_h_pass = None
    mc = get('repos/%s/commits/main' % R)
    msha = mc.get('sha') if isinstance(mc, dict) else None
    if not (isinstance(msha, str) and re.fullmatch(r'[0-9a-f]{40}', msha)):
        out('h', 'FAIL', bad(mc) or 'unverifiable main head')
    elif harness and msha != receipt_main:
        out('h', 'FAIL', 'main head changed or was unverifiable during PR receipt check; run again')
    elif desktop_fix and (res.get('g') != 'PASS' or res.get('d') != 'PASS'):
        # h fails with g/d so the wrapper never sees a lone g (or b,g) it could replace from a record.
        out('h', 'FAIL', 'desktop red fix: requires checks d and g PASS')
    elif desktop_fix and (not harness or receipt_main != msha or receipt_base != receipt_main):
        out('h', 'FAIL', 'desktop red fix: verified exact compare receipt base must equal current main')
    elif desktop_fix and desktop_fix[1] != msha:
        out('h', 'FAIL', 'desktop red fix: declared main %s is not current main %s; run again'
            % (desktop_fix[1][:12], msha[:12]))
    elif desktop_fix and (track2 or default != 'main' or base_ref != 'main'):
        out('h', 'FAIL', 'desktop red fix: PR must target main')
    elif desktop_fix and not (isinstance(cmp_, dict) and type(cmp_.get('behind_by')) is int
                              and cmp_['behind_by'] == 0):
        out('h', 'FAIL', 'desktop red fix: PR must be exactly on current main (behind_by=0)')
    else:
        wr, werr = fetch_pages(get, 'repos/%s/actions/runs?branch=main&event=push&head_sha=%s&per_page=100' % (R, msha),
                               'workflow_runs')
        if werr:
            out('h', 'FAIL', 'unverifiable runs: ' + werr)
        else:
            mine = wr
            badrun = [r for r in wr if not (
                isn(r.get('id')) and r.get('head_sha') == msha and r.get('event') == 'push'
                and r.get('head_branch') == 'main' and isinstance(r.get('status'), str)
                and (isinstance(r.get('conclusion'), str)
                     or (r.get('conclusion') is None and r.get('status') != 'completed')))]
            if badrun:
                out('h', 'FAIL', 'unverifiable runs: run record missing or contradicting id/head_sha/event/'
                    'head_branch/status/conclusion')
            elif desktop_fix and (not mine or len({r['id'] for r in mine}) != len(mine)
                                  or not all(r.get('status') == 'completed' and r.get('conclusion') == 'success'
                                             for r in mine)):
                out('h', 'FAIL', 'desktop red fix: GitHub push runs for main %s are not all complete success'
                    % msha[:12])
            elif not mine:
                out('h', 'FAIL', 'main pending: wait (no push run yet for main head %s)' % msha[:12])
            elif any(r.get('status') != 'completed' for r in mine) and (not harness or desktop_fix):
                out('h', 'FAIL', 'main pending: wait (run not completed for main head %s)' % msha[:12])
            elif desktop_fix:
                state = _harness_receipt_state('main', msha)
                if state == 'fail':
                    # Emitted once, after every other check and a late re-read of main.
                    desktop_h_pass = ('desktop red: explicit fail main receipt at %s; this PR is the declared '
                                      'desktop fix, GitHub is green' % msha[:12])
                else:
                    out('h', 'FAIL', 'desktop red fix: main receipt is %s, not an explicit fail'
                        % ('a pass' if state == 'pass' else 'missing or invalid'))
            elif harness:
                jobs_state, jobs_err, hk_warnings, red_ids = _check_harness_main_jobs(mine, get, R)
                if jobs_state == 'pending':
                    out('h', 'FAIL', 'main pending: wait (run not completed for main head %s)' % msha[:12])
                else:
                    for w in hk_warnings:
                        print('WARNING h ' + w)
                    if jobs_state == 'pass':
                        if not _harness_receipt_passes('main', msha):
                            out('h', 'FAIL', 'exact-head desktop main full-suite receipt unavailable or invalid')
                        else:
                            suffix = (' (warning: %s)' % '; '.join(hk_warnings)) if hk_warnings else ''
                            out('h', 'PASS', 'main green at %s%s' % (msha[:12], suffix))
                            h_green = True
                    else:
                        fix = a.red_main_fix
                        if fix and red_ids and all(isn(rid) and rid in fix for rid in red_ids):
                            out('h', 'PASS', 'red main, this PR is declared the fix for run %s' % ','.join(
                                str(rid) for rid in red_ids))
                            print("NOTE h the red-main-fix claim is the lead's and is not verified: "
                                  'the script does not check that this PR fixes the run')
                        else:
                            out('h', 'FAIL', 'main red: ' + jobs_err)
            elif all(r.get('conclusion') == 'success' for r in mine):
                out('h', 'PASS', 'main green at %s' % msha[:12])
                h_green = True
            else:
                red = [r for r in mine if r.get('conclusion') != 'success']
                parts = []
                for r in red:
                    jl, jerr = fetch_pages(get, 'repos/%s/actions/runs/%s/jobs?per_page=100' % (R, r.get('id')), 'jobs')
                    if jerr:
                        names = ['jobs unverifiable (%s)' % jerr]
                    else:
                        names = [jname(j.get('name')) for j in jl
                                 if j.get('conclusion') in ('failure', 'cancelled', 'timed_out')]
                    parts.append('run %s %s failing jobs: %s url %s' % (
                        r.get('id'), safe(r.get('conclusion')), ', '.join(names) or 'none listed', safe(r.get('html_url'))))
                fix = a.red_main_fix
                unnamed = [r for r in red if not (isn(r.get('id')) and r['id'] in (fix or ()))]
                if fix and not unnamed:
                    out('h', 'PASS', 'red main, this PR is declared the fix for run %s' % ','.join(
                        str(r['id']) for r in red))
                    print('NOTE h the red-main-fix claim is the lead\'s and is not verified: '
                          'the script does not check that this PR fixes the run')
                else:
                    out('h', 'FAIL', 'main red: ' + '; '.join(parts))

    # b: up to date, or a bounded, verifiably disjoint divergence from a green main
    late_err = None
    if pinned_tsha is not None:
        if target == 'main':
            late_tsha = msha if isinstance(msha, str) and HEX40.fullmatch(msha) else None
        else:
            tc2 = get('repos/%s/commits/%s' % (R, target_enc))
            ts2 = tc2.get('sha') if isinstance(tc2, dict) else None
            late_tsha = ts2 if isinstance(ts2, str) and HEX40.fullmatch(ts2) else None
        if late_tsha is None:
            late_err = 'target %s unverifiable after file evidence; run again' % safe(target)
        elif late_tsha != pinned_tsha:
            late_err = 'target %s moved (%s -> %s); run again' % (safe(target), pinned_tsha[:7], late_tsha[:7])
    e = late_err or bad(cmp_)
    if e:
        out('b', 'FAIL', e)
    else:
        bb = cmp_.get('behind_by')
        if type(bb) is int and bb == 0:
            out('b', 'PASS', 'behind_by=0')
        elif track2:
            out('b', 'FAIL', 'behind_by=%s on %s: update the branch' % (num(bb), safe(target)))
        else:
            st, detail = check_behind(get, R, default, SHA, cmp_, bb, msha if h_green else None)
            out('b', st, detail)
            if st == 'PASS':
                print('NOTE b the merged result was not tested as one tree; the PR\'s own suite or run-checks '
                      'record covers its head only')

    # i: run-checks verify, console and service only
    st, detail = check_verify(R, SHA, runner, release_root)
    out('i', st, detail)

    # j: strict authorship claim
    auth_files = ev_files if (paths is not None and not unver) else None
    if isinstance(pull, dict) and not isinstance(pull, GhError):
        st, detail = check_authorship(pull, auth_files, events_dir, desktop_dir, lane_ledger,
                                      repo=R, pr=N, exceptions_path=freeze_exceptions, store_db=store_db)
    else:
        st, detail = 'FAIL', 'unverifiable pull data'
    out('j', st, detail)

    # k: PR body lines (blocking unless K_BLOCKING is False; unverifiable 'skipped: ...' is FAIL)
    body_pull = dict(pull, _require_files_for_exists_already=True) if isinstance(pull, dict) else pull
    body_detail = check_body_lines(body_pull, R, files=auth_files, get=get, head_sha=SHA)
    if K_BLOCKING:
        if body_detail == 'PASS PR body lines':
            out('k', 'PASS', 'PR body lines')
        else:
            out('k', 'FAIL', body_detail)
    else:
        print('NOTE k ' + body_detail)

    if desktop_h_pass is not None:
        # Single h verdict. Failing h with b/g keeps the wrapper from seeing a lone b or g.
        # No gate can pin main after returning; the wrapper serializes compliant merges.
        others = sorted(k for k, v in res.items() if v != 'PASS')
        if others:
            out('h', 'FAIL', 'desktop red fix: requires all other checks PASS (not: %s)' % ','.join(others))
        else:
            late = get('repos/%s/commits/main' % R)
            late_sha = late.get('sha') if isinstance(late, dict) else None
            if late_sha != msha:
                out('h', 'FAIL', 'desktop red fix: main moved or unverifiable before result; run again')
            else:
                out('h', 'PASS', desktop_h_pass)
                print('NOTE h the desktop-red-main-fix claim is the lead\'s; the script does not check that '
                      'this PR fixes the failure')

    if 'FAIL' in res.values():
        print('RESULT FAIL ' + ','.join(k for k, v in res.items() if v == 'FAIL') + freeze.suffix)
        return 1
    if 'PARENT' in res.values():
        print('RESULT PARENT ' + ','.join(k for k, v in res.items() if v == 'PARENT') + freeze.suffix)
        return 2
    print('NEXT after merging: check the main push run for the merge commit (gh run list --repo %s --branch main '
          '--event push --commit <merge sha>); if it fails, fix forward and tell the parent.' % R)
    print(('RESULT SELF-MERGE gh pr merge %d --repo %s --merge --match-head-commit %s --body "Merged by %s"'
           % (N, R, SHA, a.role)) + freeze.suffix)
    return 0


def _open_resolved_hook(path, *, private_uid=None):
    # Pin each directory while opening the next component. A replacement
    # symlink anywhere in the resolved path must make the probe unavailable.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    components = path.lstrip(b'/').split(b'/')
    directory = os.open(b'/', directory_flags)
    try:
        for component in components[:-1]:
            child = os.open(component, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        if private_uid is not None:
            info = os.fstat(directory)
            if info.st_uid != private_uid or info.st_mode & 0o077:
                raise PermissionError('receipt directory is not private')
        return os.open(components[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                       dir_fd=directory)
    finally:
        os.close(directory)


PRE_PUSH_HOOK_MAX_BYTES = 64 * 1024


def pre_push_hook_status(repo):
    """Compare the active hook with the tracked hook using only local Git data."""
    env = os.environ.copy()
    # A caller may itself be running in another repository's Git hook.
    for key in ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_IMPLICIT_WORK_TREE',
                'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_NAMESPACE'):
        env.pop(key, None)

    def git(*args, input=None):
        return subprocess.run(
            ('git', '--no-lazy-fetch', '--no-replace-objects', '--no-optional-locks', *args),
            cwd=repo, env=env, input=input, capture_output=True, check=True, timeout=3,
        ).stdout

    try:
        resolved = git('rev-parse', '--is-inside-work-tree', '--show-prefix',
                       '--path-format=absolute', '--git-path', 'hooks/pre-push')
    except (OSError, subprocess.SubprocessError):
        return 'repository-unavailable'
    inside, _, path = resolved.partition(b'\n\n')
    if inside != b'true' or not os.path.isabs(path):
        return 'repository-unavailable'

    try:
        upstream = git('show-ref', '--verify', '--hash', 'refs/remotes/origin/main').strip().decode('ascii')
        reference = upstream + ':.githooks/pre-push'
        metadata = git('cat-file', '--batch-check=%(objecttype) %(objectsize)',
                       input=reference.encode('ascii') + b'\n')
        object_type, _, size_text = metadata.removesuffix(b'\n').partition(b' ')
        if object_type != b'blob' or not size_text.isdigit():
            return 'reference-unavailable'
        size = int(size_text)
        if size > PRE_PUSH_HOOK_MAX_BYTES:
            return 'reference-unavailable'
        expected = git('cat-file', 'blob', reference)
        if len(expected) != size:
            return 'reference-unavailable'
    except (OSError, subprocess.SubprocessError, ValueError):
        return 'reference-unavailable'

    try:
        target = os.path.realpath(path.removesuffix(b'\n'), strict=True)
        name = os.path.basename(target).lower()
        if any(term in name for term in (b'secret', b'key', b'token')):
            return 'hook-unavailable'
        with os.fdopen(_open_resolved_hook(target), 'rb', buffering=0) as hook:
            if not stat.S_ISREG(os.fstat(hook.fileno()).st_mode):
                return 'hook-unavailable'
            actual = hook.read(len(expected) + 1)
    except OSError:
        return 'hook-unavailable'
    return 'stale' if actual != expected else 'current'


def cli(hook_repo=None):
    if hook_repo is None:
        configured = os.environ.get('MERGE_GATE_HOOK_REPO')
        hook_repo = os.path.expanduser(configured) if configured else None
    if hook_repo is not None and pre_push_hook_status(hook_repo) == 'stale':
        try:
            print('WARNING: the tracked pre-push hook differs from local origin/main.',
                  file=sys.stderr)
        except OSError:
            pass  # stderr may be closed; the warning is advisory.
    return main()


if __name__ == '__main__':
    sys.exit(cli())
