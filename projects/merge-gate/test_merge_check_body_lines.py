import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

from test_merge_check_authorship import NEW, freeze_paths, mc


class BodyLines(unittest.TestCase):
    def body_note(self, body, base='main', repo='o/r'):
        return mc.check_body_lines({'created_at': '2026-01-01T00:00:00Z', 'body': body, 'base': {'ref': base}}, repo)

    def test_part_of_requires_one_whole_line(self):
        for body in ('Part of TICKET-1 extra', ' Part of TICKET-1', 'Part of TICKET-1\nPart of TICKET-2'):
            with self.subTest(body=body):
                self.assertIn('exactly one Part of', self.body_note(body + '\nTrack 1'))

    def test_closing_keywords(self):
        for verb in ('fixes', 'CLOSES', 'Resolves', 'Fix', 'close', 'resolve'):
            with self.subTest(verb=verb):
                self.assertEqual(self.body_note('Part of TICKET-1\nTrack 1\n%s\tticket-2 details' % verb),
                                 'use Part of, never Fixes/Closes')
        self.assertTrue(self.body_note('Part of TICKET-1\nTrack 1\n> Fixes TICKET-2').startswith('PASS '))

    def test_exactly_one_track_line(self):
        for track in ('', 'Track 12', 'Track 2nd', 'Track 1\nTrack 2', 'Track 1\nTrack 1'):
            with self.subTest(track=track):
                self.assertIn('exactly one Track', self.body_note('Part of TICKET-1\n' + track))
        for track in ('Track 1', 'Track 2 work', 'Track 2: work', 'Track 2—work'):
            with self.subTest(track=track):
                self.assertTrue(self.body_note('Part of TICKET-1\n' + track).startswith('PASS '))

    def test_track_two_base(self):
        for name in ('service', 'console', 'harness'):
            repo = 'example-org/' + name
            with self.subTest(repo=repo):
                body = 'Part of TICKET-1\nTrack 2'
                self.assertEqual(self.body_note(body, repo=repo),
                                 'Track 2 merges into its integration branch, not main')
                self.assertTrue(self.body_note(body, base='integration', repo=repo).startswith('PASS '))
                self.assertTrue(self.body_note('Part of TICKET-1\nTrack 1', repo=repo).startswith('PASS '))
        self.assertTrue(self.body_note(body).startswith('PASS '))

    def test_fences_and_crlf(self):
        example = 'Part of TICKET-2\r\nCloses TICKET-3\r\nTrack 2\r\n'
        for fence in ('```', '~~~'):
            with self.subTest(fence=fence):
                fenced = fence + 'text\r\n' + example + fence + '\r\n'
                self.assertTrue(self.body_note(fenced + 'Part of TICKET-1  \r\nTrack 1\r\n').startswith('PASS '))
                self.assertEqual(self.body_note(fenced), self.body_note(None))

    def test_fence_after_list_marker(self):
        # GitHub renders Part of/Track after the list-item fence as plain text.
        body = self.CLAIM + '\n- ```text\n  sample\n  ```\n\nPart of TICKET-68\nTrack 1'
        self.assertEqual(self.body_note(body), 'PASS PR body lines')
        self.assertEqual(mc.written_by_lines(body), [self.CLAIM])
        rc, lines = self.run_main(body)
        self.assertEqual(self.k_line(lines), 'CHECK k PASS PR body lines')
        self.assertNotIn('k', self.failed(lines))

    def test_fence_inside_block_quote(self):
        body = (self.CLAIM + '\n> ```text\n> Part of TICKET-999\n> Track 2\n> ```'
                '\nPart of TICKET-68\nTrack 1')
        self.assertEqual(self.body_note(body), 'PASS PR body lines')
        self.assertEqual(mc.written_by_lines(body), [self.CLAIM])

    def test_fence_inside_nested_list_item(self):
        body = (self.CLAIM + '\n- outer\n  - ```text\n    Part of TICKET-999\n'
                '    Track 1\n    ```\nPart of TICKET-68\nTrack 1')
        self.assertEqual(self.body_note(body), 'PASS PR body lines')
        self.assertEqual(mc.written_by_lines(body), [self.CLAIM])
        ordered = self.CLAIM + '\n1. ~~~text\n   sample\n   ~~~~\nPart of TICKET-1\nTrack 1'
        self.assertEqual(self.body_note(ordered), 'PASS PR body lines')

    def test_unclosed_fence_still_hides_rest(self):
        for opener in ('```text', '- ```text', '> ```text'):
            with self.subTest(opener=opener):
                body = opener + '\nPart of TICKET-1\nTrack 1'
                self.assertIn('exactly one Part of', self.body_note(body))

    def test_none_body_and_combined_warnings(self):
        missing = 'expected exactly one Part of TICKET-<digits> line; expected exactly one Track 1 or Track 2 line'
        self.assertEqual(self.body_note(None), missing)
        self.assertEqual(self.body_note('Fixes TICKET-1'), missing.replace('; ', '; use Part of, never Fixes/Closes; '))

    def test_unexpected_data_is_skipped(self):
        for pull in (None, {}, {'body': 0, 'base': {'ref': 'main'}}, {'body': '', 'base': {'ref': []}}):
            with self.subTest(pull=pull):
                self.assertTrue(mc.check_body_lines(pull, 'o/r').startswith('skipped: '))

    CLAIM = 'Written by: lead, exception: browser'

    def run_main(self, body, blocking=True):
        def gh(path, paginate=False):
            if path.endswith('/pulls/1'):
                return {'created_at': NEW, 'body': body, 'base': {'ref': 'main'}}
            raise mc.GhError('unavailable')

        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(mc, 'K_BLOCKING', blocking), contextlib.redirect_stdout(buf):
            rc = mc.main(['--repo', 'o/r', '--pr', '1', '--sha', 'a' * 40, '--role', 'lead'],
                         gh, directory, lambda *args: (0, ''), directory, '',
                         os.path.join(directory, 'ledger.md'), **freeze_paths(directory))
        return rc, buf.getvalue().splitlines()

    def failed(self, lines):
        self.assertTrue(lines[-1].startswith('RESULT FAIL '), lines[-1])
        return lines[-1][len('RESULT FAIL '):].split(',')

    def k_line(self, lines):
        j_index = next(i for i, line in enumerate(lines) if line.startswith('CHECK j '))
        self.assertEqual(sum(line.startswith(('CHECK k ', 'NOTE k ')) for line in lines), 1)
        return lines[j_index + 1]

    def test_main_k_blocks_without_part_of(self):
        rc, lines = self.run_main(self.CLAIM + '\nTrack 1')
        self.assertEqual(rc, 1)
        self.assertEqual(self.k_line(lines), 'CHECK k FAIL expected exactly one Part of TICKET-<digits> line')
        self.assertIn('k', self.failed(lines))

    def test_main_k_passes_with_both_lines(self):
        rc, lines = self.run_main(self.CLAIM + '\nPart of TICKET-1\nTrack 1')
        self.assertEqual(self.k_line(lines), 'CHECK k PASS PR body lines')
        self.assertNotIn('CHECK k PASS PASS', '\n'.join(lines))
        self.assertNotIn('k', self.failed(lines))  # other checks fail offline; k must not

    def test_main_non_text_body_fails_k(self):
        rc, lines = self.run_main(0)
        self.assertEqual(self.k_line(lines), 'CHECK k FAIL skipped: PR body is not text')
        self.assertIn('k', self.failed(lines))

    def test_main_rollback_switch_keeps_result(self):
        pass_rc, passed = self.run_main(self.CLAIM + '\nPart of TICKET-1\nTrack 1', blocking=False)
        warn_rc, warned = self.run_main(self.CLAIM, blocking=False)
        self.assertEqual(self.k_line(passed), 'NOTE k PASS PR body lines')
        self.assertEqual(self.k_line(warned), 'NOTE k ' + self.body_note(None))
        self.assertNotIn('k', self.failed(warned))
        self.assertEqual((warn_rc, warned[-1]), (pass_rc, passed[-1]))
