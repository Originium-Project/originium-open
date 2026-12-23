import contextlib
import io
import json
import os
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from test_merge_check_authorship import NEW, f, freeze_paths, mc

SHA = 'a' * 40
BASE_SHA = 'b' * 40
TARGET_SHA = 'c' * 40
MOVED_SHA = 'd' * 40
DEFAULT_SHA = 'e' * 40
ROOT_SHA = 'f' * 40
TRACK1_BODY = 'Written by: lead, exception: browser\nPart of TICKET-1\nTrack 1'
TRACK2_BODY = 'Written by: lead, exception: browser\nPart of TICKET-1\nTrack 2'
TRACK2_HEAD = 'repos/o/r/commits/track2%2Fconsole'
TRACK2_COMPARE = 'repos/o/r/compare/track2%%2Fconsole...%s' % SHA
PINNED_COMPARE = 'repos/o/r/compare/%s...%s?per_page=100&page=1' % (TARGET_SHA, SHA)
DEFAULT_COMPARE = 'repos/o/r/compare/%s...%s?per_page=100&page=' % (DEFAULT_SHA, SHA)
PULL_COMMITS = 'repos/o/r/pulls/1/commits?per_page=100'
PULL_FILES = 'repos/o/r/pulls/1/files?per_page=100'


def commit(sha, *parents, author='a@users.noreply.local', committer='noreply@github.com'):
    return {'sha': sha, 'parents': [{'sha': p} for p in parents],
            'commit': {'author': {'email': author}, 'committer': {'email': committer}}}


def graph_pages(commits, *, base=DEFAULT_SHA, merge_base=DEFAULT_SHA, status='ahead', behind=0):
    n = len(commits)
    return [dict(base_commit={'sha': base}, merge_base_commit={'sha': merge_base},
                 status=status, ahead_by=n, behind_by=behind, total_commits=n, commits=commits[i:i + 100])
            for i in range(0, max(1, n), 100)]


def sync_commits(*, bad_lane=False, side_branch=False):
    default_shas = [ROOT_SHA, *[f'{i:040x}' for i in range(1, 70)], DEFAULT_SHA]
    ancestors = [commit(sha, parent, author='old@example.org')
                 for parent, sha in zip(default_shas, default_shas[1:])]
    lane = commit('1' * 40, BASE_SHA, author='noreply@github.com' if bad_lane else 'a@users.noreply.local')
    side = [commit('2' * 40, ROOT_SHA, committer='side@example.org')] if side_branch else []
    head = commit(SHA, lane['sha'], DEFAULT_SHA, *(c['sha'] for c in side))
    pr = ancestors + [lane] + side + [head]
    outside = [commit(BASE_SHA, ROOT_SHA), lane] + side + [head]
    return pr, outside


class Track2Base(unittest.TestCase):
    def run_gate(self, body, base_ref, repo='o/r', default='main', behind_by=0,
                 *, target_shas=(BASE_SHA,), commit_count=1, api_overrides=None, red_main_fix=None, extra_args=(), events_dir=None):
        seen = []
        target_heads = iter(target_shas)
        target_sha = target_shas[0] or BASE_SHA
        base_enc = urllib.parse.quote(base_ref, safe='')
        default_enc = urllib.parse.quote(default, safe='')
        branch_compares = {'repos/%s/compare/%s...%s' % (repo, ref, SHA) for ref in (base_enc, default_enc)}
        compare = {'status': 'ahead', 'ahead_by': 1, 'behind_by': behind_by,
                   'total_commits': 1, 'commits': [{'sha': SHA, 'parents': [{'sha': target_sha}]}]}

        def gh(path, paginate=False):
            seen.append(path)
            if api_overrides is not None and path in api_overrides:
                response = api_overrides[path]
                if isinstance(response, mc.GhError):
                    raise response
                return response
            if path == 'repos/%s' % repo:
                return {'default_branch': default, 'private': True}
            if path == 'repos/%s/pulls/1' % repo:
                return {'created_at': NEW, 'body': body, 'state': 'open',
                        'head': {'sha': SHA, 'repo': {'full_name': repo}},
                        'base': {'ref': base_ref, 'sha': BASE_SHA, 'repo': {'full_name': repo}},
                        'mergeable_state': 'clean', 'commits': commit_count, 'changed_files': 1}
            if path == 'repos/%s/pulls/1/commits?per_page=100' % repo:
                return [commit(SHA, DEFAULT_SHA)]
            if path == 'repos/%s/branches/%s' % (repo, default_enc):
                return {'name': default, 'commit': {'sha': DEFAULT_SHA}}
            if path == 'repos/%s/compare/%s...%s?per_page=100&page=1' % (repo, DEFAULT_SHA, SHA):
                return graph_pages([commit(SHA, DEFAULT_SHA)])[0]
            if path in branch_compares:
                return dict(compare, files=[dict(f('src/a.py'), status='modified')])
            if path == 'repos/%s/compare/%s...%s?per_page=100&page=1' % (repo, target_sha, SHA):
                # Only the exact-SHA comparison reports a docs-only change.
                return dict(compare, base_commit={'sha': target_sha}, merge_base_commit={'sha': target_sha},
                            files=[dict(f('README.md'), status='modified', sha='e' * 40)])
            if path == 'repos/%s/commits/%s/check-runs?per_page=100' % (repo, SHA):
                return {'total_count': 1, 'check_runs': [
                    {'name': 'tests', 'status': 'completed', 'conclusion': 'success'}]}
            if path == 'repos/%s/commits/%s/status' % (repo, SHA):
                return {'state': 'success', 'total_count': 0, 'statuses': []}
            if path == 'repos/%s/commits/main' % repo:
                return {'sha': BASE_SHA}
            if path == 'repos/%s/commits/%s' % (repo, base_enc):
                return {'sha': next(target_heads)}
            if path == ('repos/%s/actions/runs?branch=main&event=push&head_sha=%s&per_page=100&page=1'
                        % (repo, BASE_SHA)):
                return {'total_count': 1, 'workflow_runs': [
                    {'id': 1, 'head_sha': BASE_SHA, 'event': 'push', 'head_branch': 'main',
                     'status': 'completed', 'conclusion': 'success'}]}
            if path == 'repos/%s/actions/runs/1/jobs?per_page=100&page=1' % repo:
                return {'total_count': 2, 'jobs': [
                    {'id': 1, 'name': 'secret-scan', 'status': 'completed', 'conclusion': 'success'},
                    {'id': 2, 'name': 'tests', 'status': 'completed', 'conclusion': 'success'}]}
            if path.endswith('/pulls/1/files?per_page=100'):
                return [dict(f('src/a.py'), status='modified')]
            raise mc.GhError('unavailable: ' + path)

        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(buf):
            args = ['--repo', repo, '--pr', '1', '--sha', SHA, '--role', 'lead']
            if red_main_fix is not None:
                args.extend(['--red-main-fix', str(red_main_fix)])
            args.extend(extra_args)
            rc = mc.main(args,
                         gh, events_dir or directory, lambda *args: (0, ''), directory, '',
                         os.path.join(directory, 'ledger.md'), **freeze_paths(directory))
        return rc, buf.getvalue().splitlines(), seen

    def test_harness_requires_exact_pr_and_desktop_main_receipts(self):
        repo = 'example-org/harness'
        common = dict(v=1, status='pass', seconds=0.5, finishedAt='2026-12-20T18:00:00Z')
        pr = dict(common, kind='pr', head=SHA, base=BASE_SHA, mapped=True, smoke=True, unmapped=['README.md'])
        main = dict(common, kind='main', head=BASE_SHA, full=True)
        checks_api = f'repos/{repo}/commits/{SHA}/check-runs?per_page=100'
        run = dict(name='tests', status='completed', conclusion='skipped')
        api = {checks_api: dict(total_count=1, check_runs=[run])}

        with tempfile.TemporaryDirectory() as directory:
            checks = Path(directory) / '.cache/merge-gate/checks'
            pr_path = checks / 'pr' / (SHA + '.json')
            main_path = checks / 'main' / (BASE_SHA + '.json')
            for path in (pr_path, main_path):
                path.parent.mkdir(mode=0o700, parents=True)

            def write(path, data):
                path.write_text(json.dumps(data) + '\n', encoding='utf-8')
                path.chmod(0o600)

            def gate(pr_status, main_status, target_repo=repo, *, fix=None):
                _, lines, _ = self.run_gate(TRACK1_BODY, 'main', target_repo, api_overrides=api, red_main_fix=fix)
                for key, status in [('d', pr_status), ('h', main_status)]:
                    self.assertTrue(any(line.startswith(f'CHECK {key} {status} ') for line in lines), lines)

            with mock.patch.object(mc.pwd, 'getpwuid', return_value=mock.Mock(pw_dir=directory)), \
                    mock.patch.dict(os.environ, {'MERGE_GATE_DESKTOP_MAIN_CHECKS': ''}):
                gate('FAIL', 'FAIL')
                gate('PASS', 'PASS', 'o/r')
                for invalid in ({'head': MOVED_SHA}, {'base': MOVED_SHA}, {'base': 'bad'}, {'mapped': 1},
                                {'smoke': False}, {'status': 'fail'}, {'unmapped': 'README.md'},
                                {'unmapped': [1]}, {'v': True}, {'seconds': True}, {'seconds': float('nan')},
                                {'seconds': -1}, {'finishedAt': '2026-12-20'}):
                    with self.subTest(pr=invalid):
                        write(pr_path, dict(pr, **invalid))
                        gate('FAIL', 'FAIL')
                write(pr_path, pr)
                gate('PASS', 'FAIL')
                pr_path.chmod(0o640)
                gate('FAIL', 'FAIL')
                pr_path.unlink()
                replacement = pr_path.with_name(MOVED_SHA + '.json')
                write(replacement, pr)
                pr_path.symlink_to(replacement)
                gate('FAIL', 'FAIL')
                pr_path.unlink()
                write(pr_path, pr)
                for invalid in ({'head': MOVED_SHA}, {'status': 'fail'}, {'full': 1}):
                    with self.subTest(main=invalid):
                        write(main_path, dict(main, **invalid))
                        gate('PASS', 'FAIL')
                main_path.write_text('{broken\n', encoding='utf-8')
                gate('PASS', 'FAIL')
                write(main_path, main)
                main_path.chmod(0)
                try:
                    gate('PASS', 'FAIL')
                finally:
                    main_path.chmod(0o600)
                write(main_path, main)
                gate('PASS', 'PASS')
                for path, record, expected in ((pr_path, pr, ('FAIL', 'PASS')),
                                               (main_path, main, ('PASS', 'FAIL'))):
                    obj = json.dumps(record)
                    for raw in (' ' + obj + '\n', '\n' + obj + '\n', obj + ' \n',
                                obj + '\r\n', obj + '\n\n', obj + '\n' + obj + '\n',
                                json.dumps(record, indent=2) + '\n', obj):
                        with self.subTest(path=path.parent.name, raw=raw):
                            path.write_text(raw, encoding='utf-8')
                            gate(*expected)
                    write(path, record)

                compare = f'repos/{repo}/compare/{BASE_SHA}...{SHA}?per_page=100&page='
                graph = graph_pages([commit(SHA, MOVED_SHA)], base=BASE_SHA, merge_base=BASE_SHA)
                api[compare + '1'] = graph[0]
                gate('FAIL', 'PASS')
                shas = [BASE_SHA, *[f'{i:040x}' for i in range(1, 101)], SHA]
                graph = graph_pages([commit(sha, parent) for parent, sha in zip(shas, shas[1:])],
                                    base=BASE_SHA, merge_base=BASE_SHA)
                api[compare + '1'] = graph[0]
                gate('FAIL', 'PASS')
                api[compare + '2'] = graph[1]
                gate('PASS', 'PASS')
                del api[compare + '1'], api[compare + '2']

                run['conclusion'] = 'failure'
                gate('FAIL', 'PASS')
                run['conclusion'] = 'skipped'
                mirror = Path(directory) / 'mirror'
                mirror.mkdir(mode=0o700)
                with mock.patch.dict(os.environ, {'MERGE_GATE_DESKTOP_MAIN_CHECKS': str(mirror)}):
                    gate('PASS', 'PASS')
                    main_path.rename(mirror / main_path.name)
                    gate('PASS', 'FAIL')
                with mock.patch.dict(os.environ, {'MERGE_GATE_DESKTOP_MAIN_CHECKS': 'mirror'}):
                    gate('PASS', 'FAIL')
                gate('PASS', 'FAIL', fix=1)
                main_runs = (f'repos/{repo}/actions/runs?branch=main&event=push'
                             f'&head_sha={BASE_SHA}&per_page=100&page=1')
                push = dict(id=1, head_sha=BASE_SHA, event='push', head_branch='main',
                            status='completed', conclusion='failure')
                api[main_runs] = dict(total_count=1, workflow_runs=[push])
                gate('PASS', 'FAIL', fix=2)
                gate('PASS', 'PASS', fix=1)
                push['conclusion'] = 'skipped'
                gate('PASS', 'FAIL')
                gate('PASS', 'FAIL', fix=2)
                gate('PASS', 'PASS', fix=1)
                push['conclusion'] = 'success'
                gate('PASS', 'FAIL', fix=1)

    def test_harness_named_recovery_preserves_red_main_policy(self):
        repo = 'example-org/harness'
        main_runs = (f'repos/{repo}/actions/runs?branch=main&event=push'
                     f'&head_sha={BASE_SHA}&per_page=100&page=1')
        push = dict(id=1, head_sha=BASE_SHA, event='push', head_branch='main',
                    status='completed')

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(mc.pwd, 'getpwuid', return_value=mock.Mock(pw_dir=directory)), \
                mock.patch.dict(os.environ, {'MERGE_GATE_DESKTOP_MAIN_CHECKS': ''}):
            for conclusion in ('failure', 'neutral', 'success'):
                with self.subTest(conclusion=conclusion):
                    api = {main_runs: dict(total_count=1, workflow_runs=[dict(push, conclusion=conclusion)])}
                    _, lines, _ = self.run_gate(TRACK1_BODY, 'main', repo, api_overrides=api, red_main_fix=1)
                    self.assertTrue(any(line.startswith('CHECK d FAIL exact-head PR smoke') for line in lines),
                                    lines)
                    if conclusion == 'success':
                        self.assertIn('CHECK h FAIL exact-head desktop main full-suite receipt unavailable or invalid',
                                      lines)
                    else:
                        self.assertIn('CHECK h PASS red main, this PR is declared the fix for run 1', lines)

    def a_line(self, lines):
        return next(l for l in lines if l.startswith('CHECK a '))

    def test_base_main_track1_a_passes(self):
        rc, lines, seen = self.run_gate(TRACK1_BODY, 'main')
        self.assertEqual(self.a_line(lines), 'CHECK a PASS open clean same-repo')
        self.assertIn('repos/o/r/compare/main...%s' % SHA, seen)

    def test_track2_base_track2_body_passes_and_compares_against_it(self):
        rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console')
        self.assertEqual(self.a_line(lines), 'CHECK a PASS open clean same-repo')
        self.assertIn('NOTE a Track 2 base track2/console: checks b and e compare against it', lines)
        self.assertIn(TRACK2_COMPARE, seen)
        self.assertIn('CHECK b PASS behind_by=0', lines)

    def assert_pinned_track2_evidence(self, lines, seen):
        self.assertIn('CHECK e PASS private repo, docs only', lines)
        self.assertIn('NOTE e pull base %s differs from target %s; using compare %s...%s (1 files)'
                      % (BASE_SHA[:7], TARGET_SHA[:7], TARGET_SHA[:7], SHA[:7]), lines)
        target_calls = [path for path in seen if path == TRACK2_HEAD or
                        (path.startswith('repos/o/r/compare/') and path != DEFAULT_COMPARE + '1')]
        self.assertEqual(target_calls, [TRACK2_COMPARE, TRACK2_HEAD, PINNED_COMPARE, TRACK2_HEAD])
        self.assertNotIn(PULL_FILES, seen)

    def test_stale_track2_base_uses_pinned_changed_paths(self):
        rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console', target_shas=(TARGET_SHA, TARGET_SHA))
        self.assert_pinned_track2_evidence(lines, seen)
        self.assertIn('CHECK b PASS behind_by=0', lines)
        self.assertEqual(rc, 0, lines)

    def test_stale_track2_base_refuses_moved_or_unverifiable_target_after_compare(self):
        for late_sha, reason in (
            (MOVED_SHA, 'moved (%s -> %s)' % (TARGET_SHA[:7], MOVED_SHA[:7])),
            (None, 'unverifiable after file evidence'),
        ):
            with self.subTest(late_sha=late_sha):
                rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console', target_shas=(TARGET_SHA, late_sha))
                self.assert_pinned_track2_evidence(lines, seen)
                self.assertIn('CHECK b FAIL target track2/console %s; run again' % reason, lines)
                self.assertEqual(rc, 1)
                self.assertEqual(lines[-1], 'RESULT FAIL b')

    def test_track2_base_refuses_unverifiable_initial_target_head(self):
        rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console', target_shas=(None,))
        self.assertIn('CHECK e FAIL unverifiable target head', lines)
        self.assertEqual([path for path in seen if path.startswith('repos/o/r/compare/')],
                         [TRACK2_COMPARE, DEFAULT_COMPARE + '1'])
        self.assertEqual(seen.count(TRACK2_HEAD), 1)
        self.assertNotIn(PULL_FILES, seen)
        self.assertEqual(rc, 1)
        self.assertEqual(lines[-1], 'RESULT FAIL e,f,g')

    def test_track2_base_behind_fails_with_ref(self):
        rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console', behind_by=3)
        self.assertIn('CHECK b FAIL behind_by=3 on track2/console: update the branch', lines)

    def test_track2_base_track1_body_fails(self):
        rc, lines, seen = self.run_gate(TRACK1_BODY, 'track2/console')
        a = self.a_line(lines)
        self.assertTrue(a.startswith('CHECK a FAIL '), a)
        self.assertIn('track2/console', a)
        self.assertIn('Track 2', a)

    def test_base_main_track2_body_a_passes_k_fails(self):
        rc, lines, seen = self.run_gate(TRACK2_BODY, 'main', repo='example-org/console')
        self.assertEqual(self.a_line(lines), 'CHECK a PASS open clean same-repo')
        self.assertIn('CHECK k FAIL Track 2 merges into its integration branch, not main', lines)

    def test_non_track2_non_default_base_fails(self):
        rc, lines, seen = self.run_gate(TRACK2_BODY, 'release/x')
        a = self.a_line(lines)
        self.assertTrue(a.startswith('CHECK a FAIL '), a)
        self.assertIn('release/x', a)
        self.assertIn('not a Track 2 base', a)

    def test_malformed_track2_refs_fail(self):
        for base in ('track2/', 'track2/a/../b'):
            with self.subTest(base=base):
                rc, lines, seen = self.run_gate(TRACK2_BODY, base)
                a = self.a_line(lines)
                self.assertTrue(a.startswith('CHECK a FAIL '), (base, a))

    def test_sync_exempts_only_pr_commits_on_the_default_branch(self):
        pr, outside = sync_commits()
        rc, lines, seen = self.run_gate(
            TRACK2_BODY, 'track2/console', default='releases/current+stable', commit_count=len(pr),
            api_overrides={PULL_COMMITS: pr, DEFAULT_COMPARE + '1': graph_pages(outside)[0],
                           PULL_FILES: [f('README.md')]})
        self.assertEqual(rc, 0, lines)
        self.assertIn('CHECK c PASS authors_noreply=True committers_ok=True commits=72 (on default: 70, checked: 2)',
                      lines)
        self.assertEqual([p for p in seen if '/branches/' in p or '/compare/' in p],
                         [TRACK2_COMPARE, 'repos/o/r/branches/releases%2Fcurrent%2Bstable', DEFAULT_COMPARE + '1'])

    def test_sync_rejects_bad_lane_and_side_branch_identities(self):
        for side_branch in (False, True):
            with self.subTest(side_branch=side_branch):
                pr, outside = sync_commits(bad_lane=not side_branch, side_branch=side_branch)
                api = {PULL_COMMITS: pr, DEFAULT_COMPARE + '1': graph_pages(outside)[0]}
                if side_branch:
                    api['repos/o/r/branches/side'] = {'name': 'side', 'commit': {'sha': '2' * 40}}
                rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console', commit_count=len(pr), api_overrides=api)
                self.assertEqual(rc, 1, lines)
                self.assertEqual(lines[-1], 'RESULT FAIL c')
                self.assertIn('CHECK c FAIL authors_noreply=%s committers_ok=%s commits=%d (on default: 70, checked: %d)'
                              % (side_branch, not side_branch, len(pr), len(pr) - 70), lines)
                self.assertNotIn('repos/o/r/branches/side', seen)

    def test_default_base_keeps_existing_identity_rules(self):
        for default in ('main', 'track2/console'):
            for bad_author in (False, True):
                with self.subTest(default=default, bad_author=bad_author):
                    email = 'noreply@github.com' if bad_author else 'a@users.noreply.local'
                    api = {PULL_COMMITS: [commit(SHA, BASE_SHA, author=email)]}
                    rc, lines, seen = self.run_gate(TRACK2_BODY, default, default=default, api_overrides=api)
                    self.assertIn('CHECK c %s authors_noreply=%s committers_ok=True commits=1'
                                  % ('FAIL' if bad_author else 'PASS', not bad_author), lines)
                    self.assertFalse(any('/branches/' in p or p.startswith(DEFAULT_COMPARE) for p in seen))

    def test_invalid_track2_base_cannot_use_default_exemptions(self):
        rc, lines, seen = self.run_gate(TRACK1_BODY, 'track2/console',
                                        api_overrides={PULL_COMMITS: [commit(SHA, BASE_SHA, author='bad@example.org')]})
        self.assertIn('CHECK c FAIL authors_noreply=False committers_ok=True commits=1', lines)
        self.assertFalse(any('/branches/' in p for p in seen))

    def test_zero_ahead_compare_proves_all_pr_commits_on_default(self):
        for status, base, behind in (('behind', DEFAULT_SHA, 1), ('identical', SHA, 0)):
            with self.subTest(status=status):
                page = graph_pages([], base=base, merge_base=SHA, status=status, behind=behind)[0]
                api = {'repos/o/r/branches/main': {'name': 'main', 'commit': {'sha': base}},
                       'repos/o/r/compare/%s...%s?per_page=100&page=1' % (base, SHA): page,
                       PULL_COMMITS: [commit(SHA, BASE_SHA, author='bad@example.org')],
                       PULL_FILES: [f('README.md')]}
                rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console', api_overrides=api)
                self.assertEqual(rc, 0, lines)
                self.assertIn('CHECK c PASS authors_noreply=True committers_ok=True commits=1 (on default: 1, checked: 0)',
                              lines)

    def test_incomplete_pr_evidence_fails_before_default_comparison(self):
        for count, pr, detail in (
            (2, [commit(SHA, BASE_SHA)], 'unverifiable commits=1 pull.commits=2'),
            (1, [dict(commit(SHA, BASE_SHA), sha=None)], 'unverifiable Track 2 PR commit SHAs'),
            (2, [commit(SHA, BASE_SHA)] * 2, 'unverifiable Track 2 PR commit SHAs'),
            (1, [commit(TARGET_SHA, BASE_SHA)], 'unverifiable Track 2 PR commit SHAs'),
        ):
            with self.subTest(count=count, pr=pr):
                rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console', commit_count=count,
                                                api_overrides={PULL_COMMITS: pr})
                self.assertIn('CHECK c FAIL ' + detail, lines)
                self.assertFalse(any('/branches/' in p for p in seen))

    def test_unverified_default_head_fails_check_c(self):
        for branch in (mc.GhError('unavailable'), {'name': 'other', 'commit': {'sha': DEFAULT_SHA}},
                       {'name': 'main', 'commit': {'sha': 'truncated'}}):
            with self.subTest(branch=branch):
                rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console',
                                                api_overrides={'repos/o/r/branches/main': branch})
                self.assertIn('CHECK c FAIL unverifiable default branch head', lines)
                self.assertEqual(lines[-1], 'RESULT FAIL c')
                self.assertNotIn(DEFAULT_COMPARE + '1', seen)

    def test_default_compare_cannot_change_parents_of_a_verified_pr_commit(self):
        page = graph_pages([commit(SHA, DEFAULT_SHA, ROOT_SHA)])[0]
        rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console',
                                        api_overrides={DEFAULT_COMPARE + '1': page})
        self.assertIn('CHECK c FAIL default branch compare contradicts PR commit parents', lines)
        self.assertEqual(lines[-1], 'RESULT FAIL c')

    def test_track2_large_pr_and_default_compare_use_separate_complete_sets(self):
        shas = [BASE_SHA, *[f'{i:040x}' for i in range(1, 268)], SHA]
        pr = [commit(sha, parent) for parent, sha in zip(shas, shas[1:])]
        pr[0]['commit']['author']['email'] = 'bad@example.org'
        # The pinned default is on a side of the graph that forked before the PR head.
        outside = pr[1:]
        default_pages = graph_pages(outside, merge_base=shas[1], status='diverged', behind=3)
        pr_pages = graph_pages(pr, base=BASE_SHA, merge_base=BASE_SHA)
        pull_compare = 'repos/o/r/compare/%s...%s?per_page=100&page=' % (BASE_SHA, SHA)
        api = {prefix + str(i): page for prefix, pages in ((pull_compare, pr_pages), (DEFAULT_COMPARE, default_pages))
               for i, page in enumerate(pages, 1)}
        api[PULL_FILES] = [f('README.md')]
        rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console', commit_count=len(pr), api_overrides=api)
        self.assertEqual(rc, 0, lines)
        self.assertIn('CHECK c PASS authors_noreply=True committers_ok=True commits=268 (on default: 1, checked: 267)',
                      lines)
        self.assertEqual([p for p in seen if '&page=' in p and '/compare/' in p],
                         [prefix + str(i) for prefix in (pull_compare, DEFAULT_COMPARE) for i in range(1, 4)])
        self.assertNotIn(PULL_COMMITS, seen)

    def test_missing_or_contradictory_graph_pages_fail_check_c(self):
        shas = [DEFAULT_SHA, *[f'{i:040x}' for i in range(1, 101)], SHA]
        outside = [commit(sha, parent) for parent, sha in zip(shas, shas[1:])]
        first, last = graph_pages(outside)
        for page, response in (
            (1, {k: v for k, v in first.items() if k != 'merge_base_commit'}),
            (1, dict(first, total_commits=100)),
            (1, dict(first, status='behind')),
            (2, mc.GhError('unavailable')),
            (2, dict(last, commits=[])),
            (2, dict(last, commits=last['commits'] * 2)),
            (2, dict(last, commits=[outside[0]])),
            (2, dict(last, commits=[commit(SHA, DEFAULT_SHA)])),
            (2, dict(last, commits=[commit(TARGET_SHA, outside[-2]['sha'])])),
            (2, dict(last, base_commit={'sha': TARGET_SHA})),
            (2, {k: v for k, v in last.items() if k != 'ahead_by'}),
            (2, dict(last, status='diverged', merge_base_commit={'sha': ROOT_SHA}, behind_by=1)),
        ):
            with self.subTest(page=page, response=repr(response)[:160]):
                api = {DEFAULT_COMPARE + '1': first, DEFAULT_COMPARE + '2': last,
                       PULL_COMMITS: [outside[-1]]}
                api[DEFAULT_COMPARE + str(page)] = response
                rc, lines, seen = self.run_gate(TRACK2_BODY, 'track2/console', api_overrides=api)
                self.assertIn('CHECK c FAIL default branch unverifiable compare', lines)
                self.assertEqual(lines[-1], 'RESULT FAIL c')

    def test_failure_table_stateful_paths(self):
        for repo in ('example-org/harness', 'example-org/console', 'example-org/service'):
            for path in ('lib/broker.mjs', 'src/quota_store.py', 'deploy/release.sh'):
                with self.subTest(repo=repo, path=path):
                    self.assertTrue(mc.is_stateful_code_path(repo, path))
            for path in ('lib/format.mjs', 'docs/billing.md', 'deploy/readme.md'):
                with self.subTest(repo=repo, path=path):
                    self.assertFalse(mc.is_stateful_code_path(repo, path))


if __name__ == '__main__':
    unittest.main()
