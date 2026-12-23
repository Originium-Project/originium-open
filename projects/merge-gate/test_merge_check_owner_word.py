import contextlib
import importlib.machinery
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path


path = Path(__file__).resolve().with_name('merge-check.py')
spec = importlib.util.spec_from_loader('merge_check', importlib.machinery.SourceFileLoader('merge_check', str(path)))
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

RECORD = ('- TICKET-7 | 2026-01-15T10:00:00Z | approved | '
          'approval (verbatim): "yes" | scope: harness PR #42 approved\n')
CLAIM = 'Written by: lead, exception: owner-word -- TICKET-7 2026-01-15'


def check_j(tmp_path, record=RECORD, pr=42, repo='example-org/harness',
            claim=CLAIM, freeze='Freeze class: owner-exception TICKET-7', file_kind='regular'):
    exceptions = tmp_path / 'freeze-exceptions.md'
    if file_kind == 'symlink':
        target = tmp_path / 'target'
        target.write_text(record)
        exceptions.symlink_to(target)
    else:
        exceptions.write_text(record if file_kind == 'regular' else record + 'x' * 65536)
    body = claim + '\n' + freeze

    def gh(api_path, paginate=False):
        if api_path == f'repos/{repo}/pulls/{pr}':
            return {'created_at': '2026-12-01T12:00:00Z', 'body': body, 'base': {'ref': 'main'}}
        raise mc.GhError('offline fixture')

    args = mc.parse(['--repo', repo, '--pr', str(pr), '--sha', 'a' * 40, '--role', 'lead'])
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        mc.check(args, gh, str(tmp_path), lambda *args: (0, ''), str(tmp_path), str(tmp_path),
                 str(tmp_path / 'ledger'), freeze_marker=tmp_path / 'missing-freeze',
                 freeze_exceptions=exceptions)
    return next(line for line in output.getvalue().splitlines() if line.startswith('CHECK j '))


CASES = [
    {'pr': 44},
    {'pr': 44, 'record': RECORD.replace('approved | approval', 'approved PR #44 | approval')},
    {'pr': 4},
    {'record': RECORD.replace('TICKET-7 |', 'TICKET-7 bad |')},
    {'record': RECORD.replace('approval (verbatim): ', '')},
    {'repo': 'example-org/other'},
    {'freeze': 'Freeze class: owner-exception TICKET-8'},
    {'claim': CLAIM.replace('2026-01-15', '2026-01-16')},
    {'file_kind': 'symlink'},
    {'file_kind': 'oversized'},
    {'freeze': '```\nFreeze class: owner-exception TICKET-7\n```'},
    {'record': RECORD.replace('scope: harness PR #42', 'scope: other harness PR #42')},
]


class OwnerWord(unittest.TestCase):
    def tmp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    def test_named_pr_passes(self):
        self.assertTrue(check_j(self.tmp()).startswith('CHECK j PASS '))


def _make_case(kwargs):
    def test(self):
        self.assertEqual(check_j(self.tmp(), **kwargs), 'CHECK j FAIL malformed Written by line')
    return test


for _n, _kwargs in enumerate(CASES, 1):
    setattr(OwnerWord, 'test_refuses_unmatched_authorization_%02d' % _n, _make_case(_kwargs))

if __name__ == '__main__':
    unittest.main()
