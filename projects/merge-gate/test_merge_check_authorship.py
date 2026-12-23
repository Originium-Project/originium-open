import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
PROPOSAL_NAME = 'merge-check.py'  # the live gate file beside this test (tests load the live file)


def load_proposal(here):
    """Load only the proposal sibling of here; a missing proposal is an error (no fallback to merge-check.py)."""
    path = os.path.join(here, PROPOSAL_NAME)
    if not os.path.isfile(path):
        raise FileNotFoundError('missing proposal: ' + path)
    spec = importlib.util.spec_from_loader('merge_check', importlib.machinery.SourceFileLoader('merge_check', path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mc = load_proposal(HERE)

U1 = '11111111-2222-3333-4444-555555555555'
U2 = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
U3 = '99999999-8888-7777-6666-555555555555'
NEW = '2026-12-01T12:00:00Z'


def pull(body, created=NEW):
    return {'created_at': created, 'body': body}


def f(name, add=1, dele=0, prev=None):
    d = {'filename': name, 'additions': add, 'deletions': dele}
    if prev:
        d['previous_filename'] = prev
    return d


def freeze_paths(directory):
    return {
        'freeze_marker': Path(directory) / 'FREEZE',
        'freeze_exceptions': Path(directory) / 'freeze-exceptions.md',
    }


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.freeze = freeze_paths(self.tmp.name)
        self.ev = os.path.join(self.tmp.name, 'events')
        self.desk = os.path.join(self.tmp.name, 'desktop')
        self.missing = os.path.join(self.tmp.name, 'nope')
        os.mkdir(self.ev)
        self.ledger = os.path.join(self.tmp.name, 'ledger.md')

    def events(self, d, recs, name='e.jsonl'):
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), 'a') as fh:
            for r in recs:
                fh.write((r if isinstance(r, str) else json.dumps(r)) + '\n')

    def write_ok(self, d, uid):
        self.events(d, [{'type': 'decision', 'delegationId': uid, 'job': {'mode': 'write'}},
                        {'type': 'attempt', 'delegationId': uid, 'status': 'completed', 'class': 'finished'}])

    def j(self, body, files=None, created=NEW, desk=None):
        return mc.check_authorship(pull(body, created), files, self.ev, desk or self.missing, self.ledger)


class Cutoff(Base):
    def test_before(self):
        self.assertEqual(self.j('', created='2026-12-01T11:59:59Z'), ('PASS', 'opened before the rule'))
        self.assertEqual(mc.check_authorship({'created_at': '2026-12-01T11:59:59Z'}, None, '', '', '')[0], 'PASS')

    def test_at_cutoff_requires_claim(self):
        self.assertEqual(self.j('nothing')[0], 'FAIL')
        self.assertEqual(self.j(None)[0], 'FAIL')
        self.assertEqual(self.j(5)[0], 'FAIL')

    def test_malformed_time(self):
        for c in (None, '', 'yesterday', '2026-12-01', '2026-12-01T12:00:00', '2026-12-01T12:00:00+00:00',
                  '2026-12-01T25:00:00Z', 20261201, '2026-12-01T12:00:00.000Z'):
            self.assertEqual(self.j('Written by: lead, exception: browser', created=c)[0], 'FAIL', c)
        self.assertEqual(mc.check_authorship({'body': 'x'}, None, '', '', '')[0], 'FAIL')
        self.assertEqual(mc.check_authorship(None, None, '', '', '')[0], 'FAIL')

    def test_selector_shape(self):
        ok = 'Written by: lead, exception: browser'
        self.assertEqual(self.j(ok)[0], 'PASS')
        self.assertEqual(self.j('intro\r\n' + ok + '\r\nmore')[0], 'PASS')
        self.assertEqual(self.j(ok + '\n' + ok)[0], 'FAIL')  # duplicate
        self.assertEqual(self.j(ok + '\nWritten by: lead, exception: docs-only')[0], 'FAIL')
        for bad in (' ' + ok, '> ' + ok, '- ' + ok, '**Written by:** lead, exception: browser',
                    'written by: lead, exception: browser', 'Written by:lead, exception: browser',
                    'Written by: nobody', 'Written by:', 'x ' + ok):
            self.assertEqual(self.j(bad)[0], 'FAIL', bad)
        self.assertEqual(self.j('```\n' + ok + '\n```')[0], 'FAIL')  # fenced is not plain text

    def test_fences(self):
        ok = 'Written by: lead, exception: browser'
        fail = ('```\n%s\n```', '~~~\n%s\n~~~', '````\n%s\n```\n%s\n````', '```\n~~~\n%s\n~~~\n```',
                '~~~~\n%s\n~~~\n~~~~', '  ```py\n%s\n  ```', '```\n%s')
        for t in fail:
            self.assertEqual(self.j(t.replace('%s', ok))[0], 'FAIL', t)
        for t in ('```\nx\n```\n%s', '~~~\nx\n~~~\n%s', '```\nx\n~~~\n```\n%s', '````\nx\n```\n````\n%s', '%s'):
            self.assertEqual(self.j(t.replace('%s', ok))[0], 'PASS', t)
        # a real line plus a fenced example is still exactly one claim
        self.assertEqual(self.j(ok + '\n```\nWritten by: lead, exception: docs-only\n```')[0], 'PASS')
        # closing fence must not carry an info string; ``` x stays open
        self.assertEqual(self.j('```\n```x\n' + ok)[0], 'FAIL')


class Layout(unittest.TestCase):
    def test_loads_live_file_only(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(FileNotFoundError):
                load_proposal(d)
            with open(os.path.join(d, 'merge-check.py.proposed'), 'w') as fh:
                fh.write("WHO = 'old proposal'\n")
            with self.assertRaises(FileNotFoundError):
                load_proposal(d)
            with open(os.path.join(d, PROPOSAL_NAME), 'w') as fh:
                fh.write("WHO = 'live'\n")
            self.assertEqual(load_proposal(d).WHO, 'live')

    def test_module_under_test_is_adjacent_proposal(self):
        self.assertTrue(mc.__file__.endswith(PROPOSAL_NAME) if hasattr(mc, '__file__') else True)
        self.assertTrue(os.path.isfile(os.path.join(HERE, PROPOSAL_NAME)))


class Exceptions(Base):
    def test_tokens_and_explanation(self):
        for t in ('browser', 'live-step', 'credentials', 'deadline-fix'):
            self.assertEqual(self.j('Written by: lead, exception: ' + t)[0], 'PASS', t)
            self.assertEqual(self.j('Written by: lead, exception: %s - half a sentence why' % t)[0], 'PASS')
            self.assertEqual(self.j('Written by: lead, exception: %s: why' % t)[0], 'PASS')
            self.assertEqual(self.j('Written by: lead, exception: %s—why' % t)[0], 'FAIL')  # no space
        for bad in ('browser, credentials', 'browser | credentials', 'browser-x', 'browser credentials',
                    'browsers', 'other', '', 'browser -x'):
            self.assertEqual(self.j('Written by: lead, exception: ' + bad)[0], 'FAIL', bad)

    def test_explanation_is_free_prose(self):
        for tail in ('browser - uses credentials', 'browser: needs credentials and docs-only', 'live-step -- few-lines'):
            self.assertEqual(self.j('Written by: lead, exception: ' + tail)[0], 'PASS', tail)

    def test_renamed_without_previous_filename(self):
        for tok in ('few-lines', 'docs-only'):
            s = 'Written by: lead, exception: ' + tok
            for extra in ({}, {'previous_filename': None}, {'previous_filename': ''}):
                e = dict(f('docs/new.md'), status='renamed', **extra)
                self.assertEqual(self.j(s, [e])[0], 'FAIL', (tok, extra))
            ok = dict(f('docs/new.md'), status='renamed', previous_filename='docs/old.md')
            self.assertEqual(self.j(s, [ok])[0], 'PASS', tok)

    def test_renamed_without_previous_filename_through_gate(self):
        base = 'b' * 40
        ren = dict(f('docs/new.md'), status='renamed', sha='c' * 40)

        def gh(path, paginate=False):
            if path.endswith('/pulls/1'):
                return {'created_at': NEW, 'body': 'Written by: lead, exception: docs-only', 'state': 'open',
                        'changed_files': 1, 'base': {'ref': 'main', 'sha': base}}
            if path == 'repos/o/r':
                return {'default_branch': 'main', 'private': True}
            if path == 'repos/o/r/commits/main':
                return {'sha': base}
            if path.endswith('/pulls/1/files?per_page=100'):
                return [ren]
            raise mc.GhError('x')
        rc, out = Gate.run_gate(self, gh)
        self.assertTrue(any(l.startswith('CHECK j FAIL') for l in out), out)

    def test_few_lines(self):
        s = 'Written by: lead, exception: few-lines - tiny'
        self.assertEqual(self.j(s, [f('src/a.py', 20, 10)])[0], 'PASS')
        self.assertEqual(self.j(s, [f('src/a.py', 20, 11)])[0], 'FAIL')  # 31
        self.assertEqual(self.j(s, [f('src/a.py'), f('src/b.py')])[0], 'FAIL')
        self.assertEqual(self.j(s, [f('src/a.py'), f('tests/t.py', 5), f('docs/x.md')])[0], 'PASS')
        self.assertEqual(self.j(s, [f('src/a.py', 5), f('tests/t.py', 20, 5)])[0], 'PASS')  # exactly 30
        self.assertEqual(self.j(s, [f('src/a.py', 5), f('tests/t.py', 20, 6)])[0], 'FAIL')  # 31
        self.assertEqual(self.j(s, None)[0], 'FAIL')
        self.assertEqual(self.j(s, [])[0], 'FAIL')

    def test_few_lines_counts_deletions_and_renames(self):
        s = 'Written by: lead, exception: few-lines'
        self.assertEqual(self.j(s, [f('src/a.py', 0, 31)])[0], 'FAIL')
        # rename of a test file into non-test code counts as outside tests/docs
        self.assertEqual(self.j(s, [f('src/a.py', 1, 0, prev='tests/test_a.py'), f('src/b.py')])[0], 'FAIL')
        self.assertEqual(self.j(s, [f('tests/b.py', 1, 0, prev='src/old.py'), f('src/c.py')])[0], 'FAIL')
        self.assertEqual(self.j(s, [f('tests/b.py', 1, 0, prev='tests/a.py'), f('src/c.py')])[0], 'PASS')

    def test_docs_only(self):
        s = 'Written by: lead, exception: docs-only'
        self.assertEqual(self.j(s, [f('docs/a.md'), f('docs/b/c.rst')])[0], 'PASS')
        self.assertEqual(self.j(s, [f('docs/a.md'), f('src/a.py')])[0], 'FAIL')
        self.assertEqual(self.j(s, [f('src/gone.py', 0, 9)])[0], 'FAIL')  # deletion of non-doc
        self.assertEqual(self.j(s, [f('docs/a.md', 1, 0, prev='src/a.py')])[0], 'FAIL')  # rename from non-doc
        self.assertEqual(self.j(s, [f('src/a.py', 1, 0, prev='docs/a.md')])[0], 'FAIL')
        self.assertEqual(self.j(s, [f('AGENTS.md')])[0], 'FAIL')
        self.assertEqual(self.j(s, None)[0], 'FAIL')


class Router(Base):
    def line(self, *ids):
        return 'Written by: router job ' + ', '.join(ids)

    def test_malformed_ids(self):
        for b in ('Written by: router job ', 'Written by: router job 11111111', 'Written by: router job ' + U1[:20],
                  'Written by: router job ' + U1 + ',', 'Written by: router job ' + U1 + ' ' + U2,
                  'Written by: router job ' + U1 + 'x', 'Written by: router job {%s}' % U1,
                  'Written by: router jobs ' + U1[:-1], 'Written by: router job ' + U1 + ', ' + U1,
                  'Written by: router job ' + U1 + ', ' + U1.upper()):
            self.assertEqual(self.j(b)[0], 'FAIL', b)

    def test_no_evidence_no_mirror_not_verified(self):
        st, d = self.j(self.line(U1))
        self.assertEqual(st, 'PASS')
        self.assertIn('not verified here', d)

    def test_local_proof(self):
        self.write_ok(self.ev, U1)
        for spelling in ('router job', 'router jobs'):
            with self.subTest(spelling=spelling):
                st, d = self.j('Written by: ' + spelling + ' ' + U1)
                self.assertEqual((st, 'not verified' in d), ('PASS', False))

    def test_known_bad_local(self):
        self.events(self.ev, [{'type': 'decision', 'delegationId': U1, 'job': {'mode': 'read'}},
                              {'type': 'attempt', 'delegationId': U1, 'status': 'completed', 'class': 'finished'}])
        self.events(self.ev, [{'type': 'decision', 'delegationId': U2, 'job': {'mode': 'write'}},
                              {'type': 'attempt', 'delegationId': U2, 'status': 'running', 'class': 'x'}])
        self.events(self.ev, [{'type': 'decision', 'delegationId': U3, 'job': {'mode': 'write'}, 'arm': 'shadow'},
                              {'type': 'attempt', 'delegationId': U3, 'status': 'completed', 'class': 'finished',
                               'arm': 'shadow'}])
        for u, word in ((U1, 'read-only'), (U2, 'incomplete'), (U3, 'shadow-only')):
            st, d = self.j(self.line(u))
            self.assertEqual(st, 'FAIL')
            self.assertIn(word, d)

    def test_dry_run_is_not_write_evidence(self):
        self.events(self.ev, [{'type': 'decision', 'delegationId': U1, 'job': {'mode': 'write'}, 'dryRun': True},
                              {'type': 'attempt', 'delegationId': U1, 'status': 'completed', 'class': 'finished'}])
        self.assertEqual(self.j(self.line(U1))[0], 'FAIL')

    def test_malformed_events(self):
        self.events(self.ev, ['not json', {'type': 'decision', 'delegationId': U1},
                              {'type': 'attempt', 'delegationId': U1, 'status': 'completed', 'class': 'finished'}])
        st, d = self.j(self.line(U1))
        self.assertEqual(st, 'FAIL')
        self.assertIn('malformed', d)

    def test_no_prefix_or_substring_authentication(self):
        longer = U1 + '-extra'
        self.write_ok(self.ev, longer)
        self.write_ok(self.ev, 'zz' + U2)
        self.events(self.ev, [{'type': 'decision', 'delegationId': U3, 'job': {'mode': 'write'},
                               'prompt': 'x ' + U1}])
        mirror = self.desk
        os.mkdir(mirror)
        for u in (U1, U2):  # present only as longer/other ids; exact match missing
            st, _ = self.j(self.line(u), desk=mirror)
            self.assertEqual(st, 'FAIL')

    def test_multiple_ids_with_mirror(self):
        self.write_ok(self.ev, U1)
        os.mkdir(self.desk)
        # U2 absent in both readable dirs
        st, d = self.j(self.line(U1, U2), desk=self.desk)
        self.assertEqual(st, 'FAIL')
        self.assertIn('absent', d)
        # U2 verified in mirror only
        self.write_ok(self.desk, U2)
        self.assertEqual(self.j(self.line(U1, U2), desk=self.desk)[0], 'PASS')
        # decision here, attempt only on the other host: not proof
        self.events(self.ev, [{'type': 'decision', 'delegationId': U3, 'job': {'mode': 'write'}}])
        self.events(self.desk, [{'type': 'attempt', 'delegationId': U3, 'status': 'completed', 'class': 'finished'}])
        self.assertEqual(self.j(self.line(U3), desk=self.desk)[0], 'FAIL')
        # known non-write in the mirror fails even if another id is verified
        self.events(self.desk, [{'type': 'decision', 'delegationId': U3[:-1] + '6', 'job': {'mode': 'review'}}])
        self.assertEqual(self.j(self.line(U1, U3[:-1] + '6'), desk=self.desk)[0], 'FAIL')

    def test_conflicting_hosts_fail(self):
        os.mkdir(self.desk)
        bad_recs = {
            'read-only': [{'type': 'decision', 'job': {'mode': 'read'}}],
            'incomplete': [{'type': 'decision', 'job': {'mode': 'write'}}],
            'shadow-only': [{'type': 'decision', 'job': {'mode': 'write'}, 'arm': 'shadow'}],
            'malformed': [{'type': 'decision'}],
        }
        for n, (word, recs) in enumerate(bad_recs.items()):
            for good_here in (True, False):
                u = '%08x-0000-0000-0000-000000000000' % (0xabc00000 + n * 2 + good_here)
                good, badd = (self.ev, self.desk) if good_here else (self.desk, self.ev)
                self.write_ok(good, u)
                self.events(badd, [dict(r, delegationId=u) for r in recs])
                st, d = self.j(self.line(u), desk=self.desk)
                self.assertEqual(st, 'FAIL', (word, good_here))
                self.assertIn(word, d)
        # write on both hosts still passes; write on one and nothing on the other passes
        self.write_ok(self.ev, U1)
        self.write_ok(self.desk, U1)
        self.assertEqual(self.j(self.line(U1), desk=self.desk)[0], 'PASS')
        self.write_ok(self.ev, U2)
        self.assertEqual(self.j(self.line(U2), desk=self.desk)[0], 'PASS')

    def test_two_visible_sources_without_record_fail(self):
        os.mkdir(self.desk)
        self.assertEqual(self.j(self.line(U1), desk=self.desk)[0], 'FAIL')

    def test_multiple_ids_without_mirror(self):
        self.write_ok(self.ev, U1)
        st, d = self.j(self.line(U1, U2))
        self.assertEqual(st, 'PASS')
        self.assertIn('1 not verified here', d)
        self.events(self.ev, [{'type': 'decision', 'delegationId': U3, 'job': {'mode': 'read'}}])
        self.assertEqual(self.j(self.line(U1, U2, U3))[0], 'FAIL')


class Lane(Base):
    def ledger_rows(self, *rows):
        with open(self.ledger, 'w') as fh:
            fh.write('\n'.join(rows) + '\n')

    def test_exact_match(self):
        self.ledger_rows('# ledger', 'CLAIM 2026-11-30T10:00:00Z 012-fix-it', 'DONE 2026-11-30T11:00:00Z 012-fix-it: ok',
                         'CLAIM 2026-11-30T10:00:00Z 013-other')
        self.assertEqual(self.j('Written by: external lane 012-fix-it')[0], 'PASS')
        self.assertEqual(self.j('Written by: external lane 013-other')[0], 'FAIL')  # claim only
        for bad in ('012-fix', '012-fix-it-2', '12-fix-it', '012-Fix-it', '012', '012-fix-it extra', '', 'x/012-fix-it'):
            self.assertEqual(self.j('Written by: external lane ' + bad)[0], 'FAIL', bad)

    def test_prefix_and_substring_rows_do_not_match(self):
        self.ledger_rows('CLAIM 2026-11-30T10:00:00Z 012-fix-it-more', 'DONE 2026-11-30T11:00:00Z 012-fix-it-more: ok',
                         ' CLAIM 2026-11-30T10:00:00Z 012-fix-it', 'note CLAIM 2026-11-30T10:00:00Z 012-fix-it',
                         'DONE 2026-11-30T11:00:00Z 012-fix-it', 'DONE bad 012-fix-it: ok')
        self.assertEqual(self.j('Written by: external lane 012-fix-it')[0], 'FAIL')

    def test_ledger_missing(self):
        self.assertEqual(self.j('Written by: external lane 012-fix-it')[0], 'FAIL')

    def test_read_only(self):
        self.ledger_rows('CLAIM 2026-11-30T10:00:00Z 012-fix-it')
        before = os.stat(self.ledger)
        self.j('Written by: external lane 012-fix-it')
        after = os.stat(self.ledger)
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))


class Gate(Base):
    def run_gate(self, gh):
        a = mc.parse(['--repo', 'o/r', '--pr', '1', '--sha', 'a' * 40, '--role', 'lead'])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mc.check(a, gh, self.ev, lambda *x: (0, ''), self.tmp.name, self.missing, self.ledger,
                          **self.freeze)
        return rc, buf.getvalue().splitlines()

    def test_freeze_uses_only_fixture_marker_and_exceptions(self):
        body = ('Written by: lead, exception: browser\nPart of TICKET-1\nTrack 1\n'
                'Freeze class: owner-exception TICKET-1')
        grant = ('- TICKET-1 | 2026-01-15T10:00:00Z | approved | '
                 'approval (verbatim): "yes" | scope: fixture only\n')

        def gh(path, paginate=False):
            if path.endswith('/pulls/1'):
                return {'created_at': NEW, 'body': body, 'base': {'ref': 'main'}}
            raise mc.GhError('offline fixture')

        simulated_live = Path(self.tmp.name) / 'simulated-live'
        simulated_live.mkdir()
        live = freeze_paths(simulated_live)
        live['freeze_marker'].write_text('active\n', encoding='utf-8')
        live['freeze_exceptions'].write_text(grant, encoding='utf-8')
        lstat = os.lstat

        def local_lstat(path, *args, **kwargs):
            self.assertNotIn(path, live.values())
            return lstat(path, *args, **kwargs)

        with mock.patch.multiple(mc, FREEZE_MARKER=live['freeze_marker'],
                                 FREEZE_EXCEPTIONS=live['freeze_exceptions']), \
                mock.patch.object(mc.os, 'lstat', side_effect=local_lstat):
            baseline = self.run_gate(gh)
            self.assertTrue(any(line.startswith('CHECK j PASS') for line in baseline[1]))
            self.assertFalse(any(line.startswith('CHECK l ') for line in baseline[1]))
            self.freeze['freeze_exceptions'].write_text(grant, encoding='utf-8')
            self.assertEqual(self.run_gate(gh), baseline)
            self.freeze['freeze_exceptions'].unlink()
            self.freeze['freeze_marker'].touch()
            self.assertEqual(self.run_gate(gh), (1, [
                'CHECK l FAIL invalid-freeze-class',
                'RESULT FAIL l [freeze-class=missing-or-invalid]',
            ]))
            self.freeze['freeze_exceptions'].write_text(grant, encoding='utf-8')
            rc, lines = self.run_gate(gh)
            self.assertEqual((rc, lines[0]), (baseline[0], 'CHECK l PASS freeze-class-allowed'))
            self.assertEqual(lines[1:-1], baseline[1][:-1])
            self.assertEqual(lines[-1], baseline[1][-1] + ' [freeze-class=owner-exception TICKET-1]')

    def test_all_api_failures_include_j(self):
        def gh(path, paginate=False):
            raise mc.GhError('down')
        rc, out = self.run_gate(gh)
        self.assertEqual(rc, 1)
        self.assertIn('CHECK j FAIL unverifiable pull data', out)
        self.assertTrue(out[-1].startswith('RESULT FAIL ') and out[-1].endswith(',h,j,k'), out[-1])

    def test_old_pr_j_passes_and_new_pr_without_claim_fails(self):
        for created, body, want in (('2026-01-01T00:00:00Z', None, 'CHECK j PASS opened before the rule'),
                                    (NEW, 'hello', 'CHECK j FAIL no Written by line')):
            def gh(path, paginate=False, created=created, body=body):
                if path.endswith('/pulls/1'):
                    return {'created_at': created, 'body': body}
                raise mc.GhError('x')
            rc, out = self.run_gate(gh)
            self.assertIn(want, out)
            self.assertEqual(sum(1 for l in out if l.startswith('CHECK j ')), 1)

    def test_changed_files_feed_exception(self):
        def gh(path, paginate=False):
            if path.endswith('/pulls/1'):
                return {'created_at': NEW, 'body': 'Written by: lead, exception: docs-only', 'state': 'open',
                        'changed_files': 1, 'base': {'ref': 'main', 'sha': 'b' * 40}}
            if path == 'repos/o/r':
                return {'default_branch': 'main', 'private': True}
            if path == 'repos/o/r/commits/main':
                return {'sha': 'b' * 40}
            if path.endswith('/pulls/1/files?per_page=100'):
                return [f('src/a.py')]
            raise mc.GhError('x')
        rc, out = self.run_gate(gh)
        self.assertTrue(any(l.startswith('CHECK j FAIL exception docs-only: non-doc') for l in out), out)


if __name__ == '__main__':
    unittest.main()
