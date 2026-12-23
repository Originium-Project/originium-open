"""Offline synthetic tests for --desktop-red-main-fix (GitHub green main, explicit desktop main-check fail)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_merge_check_track2_base as t2
from test_merge_check_authorship import f, mc
from test_merge_check_track2_base import BASE_SHA, MOVED_SHA, SHA, TRACK1_BODY

HARNESS = 'example-org/harness'
DECL = '1@' + BASE_SHA
WID = '87654321-4321-4321-8321-cba987654321'
DEC_ID = 'aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa'
ATT_ID = 'bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb'
SUB_ID = 'cccccccc-3333-4333-8333-cccccccccccc'
RID = '12345678-1234-4234-8234-123456789abc'
COMMON = dict(v=1, seconds=0.5, finishedAt='2026-12-20T18:00:00Z')
PR_REC = dict(COMMON, kind='pr', status='pass', head=SHA, base=BASE_SHA, mapped=True, smoke=True, unmapped=[])
MAIN_FAIL = dict(COMMON, kind='main', status='fail', head=BASE_SHA, full=True)
MAIN_RUNS = ('repos/%s/actions/runs?branch=main&event=push&head_sha=%s&per_page=100&page=1' % (HARNESS, BASE_SHA))
CHECKS = 'repos/%s/commits/%s/check-runs?per_page=100' % (HARNESS, SHA)
MAIN = 'repos/%s/commits/main' % HARNESS
TEST_FILE = 'tests/example.test.mjs'
PULL_FILES = 'repos/%s/pulls/1/files?per_page=100' % HARNESS
BRANCH_COMPARE = 'repos/%s/compare/main...%s' % (HARNESS, SHA)
RECEIPT_COMPARE = 'repos/%s/compare/%s...%s?per_page=100&page=1' % (HARNESS, BASE_SHA, SHA)


class Calls(dict):
    """API overrides where some paths return a different value on each successive call."""

    def __init__(self, base, **seq):
        super().__init__(base)
        self.seq = {k: list(v) for k, v in seq.items()}
        self.paths = {}

    def add(self, path, values):
        self.seq[path] = list(values)

    def __contains__(self, path):
        return path in self.seq or super().__contains__(path)

    def __getitem__(self, path):
        if path in self.seq:
            values = self.seq[path]
            return values.pop(0) if len(values) > 1 else values[0]
        return super().__getitem__(path)


def run(conclusion='success', status='completed'):
    return dict(total_count=1, workflow_runs=[dict(id=1, head_sha=BASE_SHA, event='push', head_branch='main',
                                                   status=status, conclusion=conclusion)])


class DesktopRed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'home'
        self.events = Path(self.tmp.name) / 'events'
        self.events.mkdir()
        for kind in ('pr', 'main'):
            (self.home / '.cache/merge-gate/checks' / kind).mkdir(mode=0o700, parents=True)
        for patcher in (mock.patch.object(mc.pwd, 'getpwuid', return_value=mock.Mock(pw_dir=str(self.home))),
                        mock.patch.dict(os.environ, {'MERGE_GATE_DESKTOP_MAIN_CHECKS': ''})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.write('pr', SHA, PR_REC)
        self.write('main', BASE_SHA, MAIN_FAIL)
        self.review()
        self.body = self.writer()
        self.api = {CHECKS: dict(total_count=1, check_runs=[
            dict(name='tests', status='completed', conclusion='skipped')]), MAIN_RUNS: run(),
            PULL_FILES: [f(TEST_FILE)]}
        self.api[BRANCH_COMPARE] = {'status': 'ahead', 'ahead_by': 1, 'behind_by': 0, 'total_commits': 1,
                                    'commits': [{'sha': SHA, 'parents': [{'sha': BASE_SHA}]}],
                                    'files': [f(TEST_FILE)]}

    def run_gate(self, *args, **kw):
        return t2.Track2Base.run_gate(self, *args, **kw)

    def receipt_compare(self, merge_base):
        return {'status': 'ahead', 'ahead_by': 1, 'behind_by': 0, 'total_commits': 1,
                'base_commit': {'sha': BASE_SHA}, 'merge_base_commit': {'sha': merge_base},
                'commits': [{'sha': SHA, 'parents': [{'sha': BASE_SHA}]}], 'files': [f(TEST_FILE)]}

    def write(self, kind, head, rec, mode=0o600):
        path = self.home / '.cache/merge-gate/checks' / kind / (head + '.json')
        path.write_text(json.dumps(rec) + '\n', encoding='utf-8')
        path.chmod(mode)
        return path

    def review_rows(self, provider='openai', model='gpt-5', head=SHA):
        return [dict(type='decision', schema=1, id=DEC_ID, delegationId=RID, job=dict(role='review')),
                dict(type='attempt', schema=1, id=ATT_ID, decisionId=DEC_ID, delegationId=RID,
                     status='completed', **{'class': 'finished'}, attempt=1, provider=provider,
                     profile='review', model=model),
                dict(type='review-subject', schema=1, id=SUB_ID, delegationId=RID, head=head,
                     tree='1' * 40, attempt=1, dirty=False)]

    def review(self, provider='openai', model='gpt-5', head=SHA, extra=None):
        rows = self.review_rows(provider, model, head)
        (self.events / 'r.jsonl').write_text('\n'.join(json.dumps(r) for r in rows + (extra or [])) + '\n')

    def gate(self, flag=DECL, review=True, family=True, repo=HARNESS, api=None, behind_by=0, base_ref='main',
             body=None, extra=()):
        body = self.body if body is None else body
        args = [] if flag is None else ['--desktop-red-main-fix', flag]
        if review:
            args += ['--review', RID[:8]]
        if family:
            args += ['--writer-family', 'anthropic']
        return self.run_gate(body, base_ref, repo, behind_by=behind_by, api_overrides=api or self.api,
                             extra_args=args + list(extra), events_dir=str(self.events))

    def keys(self, lines, st):
        return sorted(l.split()[1] for l in lines if l.startswith('CHECK ') and l.split()[2] == st)

    def assertAdmitted(self, rc, lines):
        self.assertEqual((rc, self.keys(lines, 'FAIL')), (0, []), lines)
        self.assertTrue(lines[-1].startswith('RESULT SELF-MERGE'), lines)
        self.assertFalse(any('declared the fix for run' in l for l in lines))

    def assertBlocked(self, rc, lines, key='h'):
        self.assertEqual(rc, 1, lines)
        self.assertIn(key, self.keys(lines, 'FAIL'), lines)
        self.assertFalse(any('declared the fix for run' in l for l in lines))

    def test_legitimate_case_and_no_special_prefix(self):
        rc, lines, _ = self.gate()
        self.assertAdmitted(rc, lines)
        h = next(l for l in lines if l.startswith('CHECK h '))
        self.assertTrue(h.startswith('CHECK h PASS desktop red:'), h)

    def test_requires_review_and_family_even_for_test_only(self):
        for kw in ({'review': False}, {'family': False}):
            self.assertBlocked(*self.gate(**kw)[:2], key='g')

    def test_review_wrong_family_or_noncovering(self):
        self.review(provider='anthropic', model='claude-x')
        self.assertBlocked(*self.gate()[:2], key='g')
        self.review(head=MOVED_SHA)
        rc, lines, _ = self.gate()
        self.assertBlocked(rc, lines, key='g')

    def test_ordinary_modes_and_numeric_regression(self):
        # no flag, main receipt fail, GitHub green: still red (receipt not pass)
        rc, lines, _ = self.gate(flag=None)
        self.assertBlocked(rc, lines)
        # numeric fix on GitHub red still gets the legacy prefix
        self.api[MAIN_RUNS] = run('failure')
        rc, lines, _ = self.run_gate(TRACK1_BODY, 'main', HARNESS, api_overrides=self.api, red_main_fix=1)
        self.assertIn('CHECK h PASS red main, this PR is declared the fix for run 1', lines)

    def test_parser_strictness(self):
        base = ['--repo', HARNESS, '--pr', '1', '--sha', SHA, '--role', 'lead']
        mc.parse(base + ['--desktop-red-main-fix', DECL])
        for bad in ('1', '1@' + BASE_SHA[:39], '1@' + BASE_SHA.upper(), '2@' + BASE_SHA, '01@' + BASE_SHA,
                    '1@' + BASE_SHA + ' ', ' 1@' + BASE_SHA, '1@main', '1,2@' + BASE_SHA, ''):
            with self.assertRaises(mc.Usage, msg=bad):
                mc.parse(base + ['--desktop-red-main-fix', bad])
        for extra in (['--desktop-red-main-fix', DECL], ['--red-main-fix', '1']):
            with self.assertRaises(mc.Usage):
                mc.parse(base + ['--desktop-red-main-fix', DECL] + extra)
        with self.assertRaises(mc.Usage):
            mc.parse(['--repo', 'o/r'] + base[2:] + ['--desktop-red-main-fix', DECL])
        with self.assertRaises(mc.Usage):
            mc.parse(['--repo', HARNESS.swapcase()] + base[2:] + ['--desktop-red-main-fix', DECL])

    def test_wrong_repo_through_main_and_mismatched_or_moved_sha(self):
        rc, lines, _ = self.gate(repo='o/r')
        self.assertEqual((rc, lines), (3, ['RESULT FAIL usage desktop-red-main-fix']))
        for flag in ('1@' + MOVED_SHA, '2@' + BASE_SHA):
            rc, lines, _ = self.gate(flag=flag)
            if flag.startswith('2'):
                self.assertEqual(rc, 3)
            else:
                self.assertBlocked(rc, lines)

    def test_track2_target_rejected(self):
        rc, lines, _ = self.gate(base_ref='track2/x', body=self.body.replace('Track 1', 'Track 2'))
        self.assertNotEqual(rc, 0)
        self.assertIn('h', self.keys(lines, 'FAIL'))

    def test_receipt_states_fail_closed(self):
        path = self.home / '.cache/merge-gate/checks/main' / (BASE_SHA + '.json')
        good = json.dumps(MAIN_FAIL)
        cases = [dict(MAIN_FAIL, status='pass'), dict(MAIN_FAIL, head=MOVED_SHA), dict(MAIN_FAIL, full=False),
                 dict(MAIN_FAIL, v=True), dict(MAIN_FAIL, status='failed'), dict(MAIN_FAIL, extra=1),
                 dict(MAIN_FAIL, seconds=float('nan')), dict(MAIN_FAIL, kind='pr')]
        for rec in cases:
            self.write('main', BASE_SHA, rec)
            self.assertBlocked(*self.gate()[:2])
        for raw in ('{broken\n', good, ' ' + good + '\n', good + '\n' + good + '\n', good.replace('}', ', "v": 1}') + '\n',
                    '[1]\n', ''):
            path.write_text(raw)
            path.chmod(0o600)
            self.assertBlocked(*self.gate()[:2])
        self.write('main', BASE_SHA, MAIN_FAIL, mode=0o640)
        self.assertBlocked(*self.gate()[:2])
        path.unlink()
        self.assertBlocked(*self.gate()[:2])  # missing
        other = path.with_name('x.json')
        other.write_text(good + '\n')
        other.chmod(0o600)
        path.symlink_to(other)
        self.assertBlocked(*self.gate()[:2])
        path.unlink()
        self.write('main', BASE_SHA, MAIN_FAIL)
        self.assertAdmitted(*self.gate()[:2])

    def test_state_helper_is_tri_state(self):
        self.assertEqual(mc._harness_receipt_state('main', BASE_SHA), 'fail')
        self.write('main', BASE_SHA, dict(MAIN_FAIL, status='pass'))
        self.assertEqual(mc._harness_receipt_state('main', BASE_SHA), 'pass')
        self.write('main', BASE_SHA, dict(MAIN_FAIL, full=0))
        self.assertEqual(mc._harness_receipt_state('main', BASE_SHA), 'invalid')
        self.assertEqual(mc._harness_receipt_state('main', 'zz'), 'invalid')

    def test_regular_pass_stops(self):
        self.write('main', BASE_SHA, dict(MAIN_FAIL, status='pass'))
        rc, lines, _ = self.gate()
        self.assertBlocked(rc, lines)
        self.assertIn('not an explicit fail', ' '.join(l for l in lines if l.startswith('CHECK h')))

    def test_missing_pr_proof(self):
        (self.home / '.cache/merge-gate/checks/pr' / (SHA + '.json')).unlink()
        self.assertBlocked(*self.gate()[:2], key='d')

    def test_github_pending_missing_and_red(self):
        for runs in (run(None, 'queued'), run(None, 'in_progress'), dict(total_count=0, workflow_runs=[]),
                     run('failure'), run('cancelled'), run('skipped')):
            self.api[MAIN_RUNS] = runs
            rc, lines, _ = self.gate()
            self.assertBlocked(rc, lines)
            self.assertFalse(any('main pending: wait' in l for l in lines), lines)
        dup = run()
        dup['workflow_runs'] = dup['workflow_runs'] * 2
        dup['total_count'] = 2
        self.api[MAIN_RUNS] = dup
        self.assertBlocked(*self.gate()[:2])

    def test_unknown_review_never_leaves_lone_g_for_gate_record(self):
        # The wrapper's GATE_RECORD substitution needs the result to be exactly "RESULT FAIL g" or "b,g".
        (self.events / 'r.jsonl').unlink()
        for behind in (0, 1):
            rc, lines, _ = self.gate(behind_by=behind)
            self.assertEqual(rc, 1, lines)
            self.assertTrue(any(l.startswith('CHECK g FAIL') and 'unknown delegation' in l for l in lines), lines)
            fails = self.keys(lines, 'FAIL')
            self.assertIn('g', fails)
            self.assertIn('h', fails)
            self.assertNotIn(lines[-1], ('RESULT FAIL g', 'RESULT FAIL b,g'))
            self.assertFalse(any(l.startswith('CHECK h FAIL main pending') for l in lines))
            self.assertEqual(sum(l.startswith('CHECK h ') for l in lines), 1, lines)

    def test_g_fails_with_h_for_ordinary_g_failures_too(self):
        rc, lines, _ = self.gate(review=False)
        self.assertEqual(lines[-1], 'RESULT FAIL g,h')

    def test_test_only_file_is_risky_and_needs_review(self):
        _, lines, _ = self.gate()
        g = next(l for l in lines if l.startswith('CHECK g '))
        self.assertIn('risky(desktop-red-main-fix lines=', g)

    def test_duplicate_identity_options_rejected(self):
        base = ['--repo', HARNESS, '--pr', '1', '--sha', SHA, '--role', 'lead', '--desktop-red-main-fix', DECL]
        mc.parse(base + ['--review', RID[:8], '--review', RID[:8], '--writer-family', 'anthropic',
                         '--writer-family', 'openai'])
        for dup in (['--pr', '1'], ['--pr=1'], ['--sha', SHA], ['--sha=' + SHA], ['--role', 'lead'],
                    ['--role=lead'], ['--repo', HARNESS], ['--repo=' + HARNESS]):
            for argv in (base + dup, dup + base):
                with self.assertRaises(mc.Usage, msg=argv):
                    mc.parse(argv)
        with mock.patch.object(mc.sys, 'argv', ['merge-check.py'] + base + ['--pr', '1']):
            with self.assertRaises(mc.Usage):
                mc.parse(None)
        mc.parse(base[:8] + ['--pr', '1'])  # ordinary mode: repeats still last-wins

    def writer(self, provider='anthropic', model='claude-x', mirror=None):
        wid = WID
        rows = [dict(type='decision', delegationId=wid, job=dict(mode='write')),
                dict(type='attempt', delegationId=wid, status='completed', **{'class': 'finished'},
                     attempt=1, provider=provider, model=model)]
        (self.events / 'w.jsonl').write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
        return 'Written by: router job %s\nPart of TICKET-1\nTrack 1' % wid

    def test_router_writer_evidence_must_match_declared_family(self):
        body = self.writer()
        self.assertAdmitted(*self.gate(body=body)[:2])
        # declared family differs from router evidence (and the reviewer is openai, so only evidence can catch it)
        rc, lines, _ = self.run_gate(body, 'main', HARNESS, behind_by=0, api_overrides=self.api,
                                     extra_args=['--desktop-red-main-fix', DECL, '--review', RID[:8],
                                                 '--writer-family', 'google'], events_dir=str(self.events))
        self.assertBlocked(rc, lines, key='g')
        self.assertTrue(any('disagrees with router evidence' in l for l in lines), lines)
        # unknown writer family fails closed
        body = self.writer(provider='x', model='mystery')
        self.assertBlocked(*self.gate(body=body)[:2], key='g')

    def test_completed_shadow_does_not_veto_production_writer(self):
        body = self.writer()
        wid = WID
        shadow = [dict(type='decision', delegationId=wid, arm='shadow', job=dict(mode='write')),
                  dict(type='attempt', delegationId=wid, arm='shadow', status='completed',
                       **{'class': 'finished'}, attempt=1, provider='google', model='gemini-2.5-pro')]
        with (self.events / 'w.jsonl').open('a') as fh:
            fh.write('\n'.join(json.dumps(r) for r in shadow) + '\n')
        self.assertEqual(mc.router_writer_families(body, str(self.events), None), (None, {'anthropic'}))
        self.assertAdmitted(*self.gate(body=body)[:2])
        # shadow-only evidence is not production proof: fail closed
        (self.events / 'w.jsonl').write_text('\n'.join(json.dumps(r) for r in shadow) + '\n')
        err, fams = mc.router_writer_families(body, str(self.events), None)
        self.assertIsNone(fams)
        self.assertIn('router writer 87654321', err)
        self.assertBlocked(*self.gate(body=body)[:2], key='g')

    def test_late_others_path_blocks_h(self):
        rc, lines, _ = self.gate(body=self.body.replace('Part of TICKET-1\n', ''))
        self.assertBlocked(rc, lines)
        self.assertTrue(any(l.startswith('CHECK h FAIL desktop red fix: requires all other checks PASS')
                            for l in lines), lines)

    def test_desktop_requires_verified_router_writer(self):
        # Ordinary j-passing claims never grant the exception; unverifiable router ids fail too.
        bad = [TRACK1_BODY, 'Written by: router job %s\nPart of TICKET-1\nTrack 1' % '11111111-1111-4111-8111-111111111111',
               'Written by: router job not-a-uuid\nPart of TICKET-1\nTrack 1']
        for body in bad:
            rc, lines, _ = self.gate(body=body)
            self.assertBlocked(rc, lines, key='g')
        self.assertTrue(any('requires a verifiable' in l for l in self.gate(body=TRACK1_BODY)[1]))
        (self.events / 'w.jsonl').unlink()
        self.assertBlocked(*self.gate()[:2], key='g')

    def test_desktop_primary_review_linkage(self):
        other = 'dddddddd-4444-4444-8444-dddddddddddd'
        def put(rows):
            (self.events / 'r.jsonl').write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
        def blocked(rows, msg=None):
            put(rows)
            rc, lines, _ = self.gate()
            self.assertBlocked(rc, lines, key='g')
            if msg:
                self.assertTrue(any(msg in l for l in lines), lines)
        good = self.review_rows()
        put(good)
        self.assertAdmitted(*self.gate()[:2])
        # attempt linked to a non-review decision plus an unrelated review decision
        w = dict(type='decision', schema=1, id=other, delegationId=RID, job=dict(mode='write'))
        rows = [dict(r) for r in good]
        rows[1]['decisionId'] = other
        blocked([rows[0], w] + rows[1:], 'valid linked review decision')
        rows[1]['decisionId'] = 'eeeeeeee-5555-4555-8555-eeeeeeeeeeee'  # no linked decision
        blocked(rows, 'no unique linked decision')
        dup = dict(good[0])
        blocked([good[0], dup] + good[1:], 'no unique linked decision')
        r2 = [dict(r) for r in good]
        del r2[1]['decisionId']
        blocked(r2, 'no unique linked decision')
        r3 = [dict(r) for r in good]
        r3[0]['schema'] = 2
        blocked(r3, 'valid linked review decision')
        blocked(good[:2], 'one subject')  # missing subject
        blocked(good + [dict(good[2], id=other)], 'one subject')  # conflicting subjects
        blocked(good[:2] + [dict(good[2], dirty=True)], 'malformed or dirty')
        blocked(good[:2] + [dict(good[2], tree='x')], 'malformed or dirty')
        # ordinary (non-desktop) resolution keeps the old lenient behaviour
        put([dict(type='decision', delegationId=RID, job=dict(role='review')),
             dict(type='attempt', delegationId=RID, status='completed', **{'class': 'finished'},
                  attempt=1, provider='openai', model='gpt-5')])
        args = (RID, str(self.events), ['anthropic'], False)
        self.assertTrue(mc.resolve_review(*args)[0])
        self.assertFalse(mc.resolve_review(*args, drop_shadow=True)[0])

    def test_desktop_filters_primary_shadow_review(self):
        shadow = [dict(type='decision', delegationId=RID, arm='shadow', job=dict(role='review')),
                  dict(type='attempt', delegationId=RID, arm='shadow', status='completed',
                       **{'class': 'finished'}, attempt=1, provider='openai', model='gpt-5'),
                  dict(type='review-subject', delegationId=RID, arm='shadow', schema=1, head=SHA,
                       tree='1' * 40, attempt=1, dirty=False)]
        def put(rows):
            (self.events / 'r.jsonl').write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
        put(shadow)  # shadow-only
        args = (RID, str(self.events), ['anthropic'], True, SHA, lambda p: {}, HARNESS)
        # the keyword is the only difference: ordinary default is unchanged, desktop drops primary shadow rows
        self.assertEqual(mc.resolve_review(*args)[2:], mc.resolve_review(*args, drop_shadow=False)[2:])
        self.assertIn('unknown delegation', mc.resolve_review(*args, drop_shadow=True)[1])
        rc, lines, _ = self.gate()
        self.assertBlocked(rc, lines, key='g')
        self.assertTrue(any('unknown delegation' in l for l in lines), lines)
        # wrong-family production plus good-looking shadow
        prod = self.review_rows('anthropic', 'claude-x')
        put(prod + shadow)
        self.assertBlocked(*self.gate()[:2], key='g')
        # good production plus shadow still passes
        self.review(extra=shadow)
        self.assertAdmitted(*self.gate()[:2])

    def test_receipt_base_divergence_fails_at_d_and_h(self):
        # Pinned compare is graph-consistent and truly diverged (merge base and commit parent are MOVED_SHA, one
        # commit behind) while the stale symbolic compare still says behind_by=0.
        cmp_ = self.receipt_compare(MOVED_SHA)
        cmp_.update(status='diverged', behind_by=1, base_commit={'sha': BASE_SHA},
                    commits=[{'sha': SHA, 'parents': [{'sha': MOVED_SHA}]}])
        # Fixture self-check: valid pinned metadata, graph connected, and only the exact-base guard can reject it.
        self.assertEqual(mc.pinned_compare_metadata(cmp_, BASE_SHA, SHA), (MOVED_SHA, 'diverged', 1, 1))
        self.assertTrue(mc.compare_graph_matches(cmp_['commits'], BASE_SHA, SHA, MOVED_SHA))
        self.assertEqual(self.api[BRANCH_COMPARE]['behind_by'], 0)
        self.api[RECEIPT_COMPARE] = cmp_
        rc, lines, _ = self.gate()
        self.assertBlocked(rc, lines, key='d')
        self.assertTrue(any('receipt base != main' in l for l in lines if l.startswith('CHECK d ')), lines)
        self.assertIn('h', self.keys(lines, 'FAIL'))
        self.assertEqual(sum(l.startswith('CHECK h ') for l in lines), 1, lines)

    def test_late_main_movement_fails_closed_with_single_h(self):
        # Reads of main: d receipt, pin, h, then the final re-read. Move only the last one.
        for moves in ([BASE_SHA, BASE_SHA, BASE_SHA, MOVED_SHA], [BASE_SHA, BASE_SHA, BASE_SHA, None]):
            api = Calls(self.api)
            api.add(MAIN, [{'sha': s} if s else {} for s in moves])
            rc, lines, _ = self.gate(api=api)
            self.assertBlocked(rc, lines)
            self.assertEqual([l for l in lines if l.startswith('CHECK h ')],
                             ['CHECK h FAIL desktop red fix: main moved or unverifiable before result; run again'])

    def test_main_moving_between_calls_blocks(self):
        for index in range(3):
            moves = [BASE_SHA] * 4
            moves[index] = MOVED_SHA
            api = Calls(self.api)
            api.add(MAIN, [{'sha': s} for s in moves])
            rc, lines, _ = self.gate(api=api)
            self.assertNotEqual(rc, 0, (index, lines))
            self.assertIn('h', self.keys(lines, 'FAIL'), (index, lines))
            self.assertEqual(sum(l.startswith('CHECK h ') for l in lines), 1, lines)
        api = Calls(self.api)
        api.add(MAIN, [{'sha': BASE_SHA}] * 4)
        self.assertAdmitted(*self.gate(api=api)[:2])

    def test_behind_never_admitted_even_as_lone_b(self):
        self.api[BRANCH_COMPARE] = dict(self.api[BRANCH_COMPARE], behind_by=1)
        rc, lines, _ = self.gate(behind_by=1)
        self.assertBlocked(rc, lines)
        self.assertNotIn('RESULT FAIL b', lines)  # wrapper lone-b fallback must not apply
        self.assertIn('h', self.keys(lines, 'FAIL'))
        self.assertIn(lines[-1], ('RESULT FAIL b,d,h', 'RESULT FAIL b,h', 'RESULT FAIL d,h'))
        self.assertEqual(sum(l.startswith('CHECK h ') for l in lines), 1, lines)

    def test_other_checks_remain_blocking(self):
        self.api[CHECKS] = dict(total_count=1, check_runs=[
            dict(name='tests', status='completed', conclusion='failure')])
        self.assertBlocked(*self.gate()[:2], key='d')


if __name__ == '__main__':
    unittest.main()
