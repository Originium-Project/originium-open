import contextlib
import io
import tempfile
import unittest

from test_merge_check_authorship import f, freeze_paths, mc


HEAD = 'a' * 40
BASE = 'b' * 40
PULL_COMMITS = 'repos/o/r/pulls/1/commits?per_page=100'
COMPARE = f'repos/o/r/compare/{BASE}...{HEAD}?per_page=100&page='
PASS = 'CHECK c PASS authors_noreply=True committers_ok=True commits=%d'
BAD_COMPARE = 'CHECK c FAIL unverifiable compare'


def commit(sha, parent):
    return {'sha': sha, 'parents': [{'sha': parent}], 'commit': {
        'author': {'email': 'author@users.noreply.local'},
        'committer': {'email': 'noreply@github.com'},
    }}


def compare_pages(count):
    shas = [BASE] + [f'{i:040x}' for i in range(1, count)] + [HEAD]
    commits = [commit(sha, parent) for parent, sha in zip(shas, shas[1:])]
    pages = [dict(total_commits=count, ahead_by=count, base_commit={'sha': BASE},
                  commits=commits[i:i + 100]) for i in range(0, count, 100)]
    pages[0]['files'] = [dict(f(f'file-{i}.md'), sha=BASE, status='modified') for i in range(300)]
    return pages


class LargePr(unittest.TestCase):
    def run_gate(self, count, pages=(), *, base=BASE, head=HEAD):
        responses = {
            'repos/o/r': {'default_branch': 'main', 'private': True},
            'repos/o/r/pulls/1': {
                'state': 'open', 'mergeable_state': 'clean', 'commits': count, 'changed_files': 1,
                'created_at': '2026-01-01T00:00:00Z',
                'body': 'Part of TICKET-1\nTrack 1',
                'base': {'sha': base, 'ref': 'main', 'repo': {'full_name': 'o/r'}},
                'head': {'sha': head, 'repo': {'full_name': 'o/r'}},
            },
            f'repos/o/r/compare/main...{HEAD}': {'behind_by': 0},
            f'repos/o/r/commits/{HEAD}/check-runs?per_page=100': {
                'total_count': 1,
                'check_runs': [{'name': 'tests', 'status': 'completed', 'conclusion': 'success'}],
            },
            f'repos/o/r/commits/{HEAD}/status': {'state': 'success', 'total_count': 0, 'statuses': []},
            'repos/o/r/commits/main': {'sha': BASE},
            f'repos/o/r/actions/runs?branch=main&event=push&head_sha={BASE}&per_page=100&page=1': {
                'total_count': 1, 'workflow_runs': [{'id': 1, 'head_sha': BASE, 'event': 'push',
                    'head_branch': 'main', 'status': 'completed', 'conclusion': 'success'}],
            },
            'repos/o/r/pulls/1/files?per_page=100': [f('README.md')],
            PULL_COMMITS: [{'commit': commit(HEAD, BASE)['commit']}] * min(count, 250),
        }
        responses.update({COMPARE + str(i): page for i, page in enumerate(pages, 1) if page is not None})
        calls = []

        def gh(path, paginate=False):
            calls.append((path, paginate))
            if path not in responses:
                raise mc.GhError('missing fixture')
            return responses[path]

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(output):
            rc = mc.main(['--repo', 'o/r', '--pr', '1', '--sha', HEAD, '--role', 'lead'], gh,
                         events_dir='', release_root='', desktop_dir='', lane_ledger='',
                         **freeze_paths(directory))
        lines = output.getvalue().splitlines()
        evidence_calls = [(path, paginate) for path, paginate in calls
                          if path == PULL_COMMITS or ('/compare/' in path and '&page=' in path)]
        return rc, lines, evidence_calls

    def test_250_uses_pull_commits_without_requiring_compare_shape(self):
        rc, lines, calls = self.run_gate(250)
        self.assertEqual(rc, 0, lines)
        self.assertIn(PASS % 250, lines)
        self.assertEqual(calls, [(PULL_COMMITS, True)])

    def test_large_pr_uses_all_pinned_pages_even_with_truncated_files(self):
        for count in (251, 268, 500):
            with self.subTest(count=count):
                pages = compare_pages(count)
                rc, lines, calls = self.run_gate(count, pages)
                self.assertEqual(rc, 0, lines)
                self.assertIn(PASS % count, lines)
                self.assertEqual(calls, [(COMPARE + str(i), False) for i in range(1, len(pages) + 1)])

    def test_absent_or_short_non_final_page_fails(self):
        for absent in (True, False):
            with self.subTest(absent=absent):
                pages = compare_pages(268)
                if absent:
                    pages[1] = None
                else:
                    pages[1]['commits'].pop()
                rc, lines, calls = self.run_gate(268, pages)
                self.assertEqual(rc, 1, lines)
                self.assertIn(BAD_COMPARE, lines)
                self.assertEqual(lines[-1], 'RESULT FAIL c')
                self.assertEqual(calls, [(COMPARE + '1', False), (COMPARE + '2', False)])

    def test_count_mismatch_fails(self):
        for page, total in ((0, 267), (1, 269), (1, '268')):
            with self.subTest(page=page, total=total):
                pages = compare_pages(268)
                pages[page]['total_commits'] = total
                rc, lines, _ = self.run_gate(268, pages)
                self.assertEqual(rc, 1, lines)
                self.assertIn(BAD_COMPARE, lines)

    def test_bad_author_on_second_page_fails(self):
        pages = compare_pages(268)
        pages[1]['commits'][0]['commit']['author']['email'] = 'noreply@github.com'
        rc, lines, _ = self.run_gate(268, pages)
        self.assertEqual(rc, 1, lines)
        self.assertIn('CHECK c FAIL authors_noreply=False committers_ok=True commits=268', lines)

    def test_duplicate_malformed_or_wrong_final_sha_fails(self):
        for page, index, sha in ((1, 0, f'{1:040x}'), (1, 0, 'bad-sha'), (2, -1, 'c' * 40)):
            with self.subTest(page=page, index=index, sha=sha):
                pages = compare_pages(268)
                pages[page]['commits'][index]['sha'] = sha
                rc, lines, _ = self.run_gate(268, pages)
                self.assertEqual(rc, 1, lines)
                self.assertIn(BAD_COMPARE, lines)

    def test_requires_valid_base_and_matching_head_before_compare(self):
        for base, head, bad_field in ((None, HEAD, 'base'), (BASE, None, 'head'), (BASE, 'c' * 40, 'head')):
            with self.subTest(base=base, head=head):
                rc, lines, calls = self.run_gate(268, base=base, head=head)
                self.assertEqual(rc, 1, lines)
                self.assertIn(f'CHECK c FAIL unverifiable pull {bad_field} sha', lines)
                self.assertEqual(calls, [])
