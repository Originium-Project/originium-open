"""Regression tests for Codex and Gemini draft/wrap verification in nudge.sh."""
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

PATCHED = Path(__file__).resolve().parent / 'nudge.sh'
RULE = '─' * 80
DIM_PLACEHOLDER = '\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m'
INFO = '  example-model medium · /home/user/project'
SHORTCUTS_W = '  ← for agents · ? for shortcuts    ⚠ 2 warnings · f2 to view'
WARNINGS_ONLY = '                                    ⚠ 2 warnings · f2 to view'
GEM_FOOT = '? for shortcuts   auto · Gemini Example · high · 1 task(s) · /tasks'
GEM_QUOTA = 'quota · 3p-5h 50% · 3p-weekly 50% · gemini-5h 50% · gemini-weekly 50%'
GEM_MODE = '                                                auto · Gemini Example · high'
GEM_MODE_EMPTY = '? for shortcuts                                 auto · Gemini Example · high'
GEM_MODE_TASKS = GEM_MODE + ' · 1 task(s) · /tasks'
GEM_MODE_TASKS_EMPTY = '? for shortcuts                                 auto · Gemini Example · high · 1 task(s) · /tasks'
GEM_PLACEHOLDER = '> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)'


def gem_frame(prompt, mode=GEM_MODE, extra=()):
    return '\n'.join([RULE, *prompt, RULE, *extra, mode, GEM_QUOTA]) + '\n'


def make_script(d, name, body):
    p = Path(d) / name
    p.write_text('#!/usr/bin/env bash\n' + body, encoding='utf-8')
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return str(p)


class CodexAndGeminiDraftFixTests(unittest.TestCase):
    def _run_nudge(self, msg, pane_after_paste, empty_cap=None, pane_after_enter=None,
                   cx_paste=None, cy_paste=1, enter_behavior='clear', initial_shortcuts=SHORTCUTS_W):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / 'bin'
            bin_dir.mkdir()
            state = Path(tmp) / 'state'
            enters = Path(tmp) / 'enters'
            state.write_text('empty', encoding='utf-8')
            msg_file = Path(tmp) / 'msg.txt'
            msg_file.write_text(msg + '\n', encoding='utf-8')

            if empty_cap is None:
                empty_lines = [RULE, DIM_PLACEHOLDER, RULE, INFO]
                if initial_shortcuts:
                    empty_lines.append(initial_shortcuts)
                empty_cap = '\n'.join(empty_lines) + '\n'
            after_enter_cap = empty_cap if pane_after_enter is None else pane_after_enter
            cx_p = len(msg) + 2 if cx_paste is None else cx_paste

            (Path(tmp) / 'empty.cap').write_text(empty_cap, encoding='utf-8')
            (Path(tmp) / 'pasted.cap').write_text(pane_after_paste, encoding='utf-8')
            (Path(tmp) / 'after.cap').write_text(after_enter_cap, encoding='utf-8')

            make_script(bin_dir, 'tmux', f'''
cmd="$1"; shift
case "$cmd" in
  has-session) exit 1 ;;
  display-message)
    st=$(cat "{state}")
    if [ "$st" = "pasted" ] || [ "$st" = "stuck" ]; then echo "{cx_p} {cy_paste}"; else echo "2 1"; fi
    ;;
  capture-pane)
    st=$(cat "{state}")
    if [ "$st" = "pasted" ] || [ "$st" = "stuck" ]; then cat "{tmp}/pasted.cap"
    elif [ "$st" = "sent" ]; then cat "{tmp}/after.cap"
    else cat "{tmp}/empty.cap"; fi
    ;;
  send-keys)
    for a in "$@"; do
      if [ "$a" = "Enter" ]; then
        echo e >> "{enters}"
        n=$(wc -l < "{enters}")
        if [ "{enter_behavior}" = "clear" ]; then echo sent > "{state}"
        elif [ "{enter_behavior}" = "second" ] && [ "$n" -ge 2 ]; then echo sent > "{state}"
        else echo stuck > "{state}"; fi
      elif [ "$a" = "-l" ]; then
        echo pasted > "{state}"
      fi
    done
    exit 0
    ;;
esac
exit 0
''')
            iso = Path(tmp) / 'iso'
            iso.mkdir()
            nudge_copy = iso / 'nudge.sh'
            nudge_copy.write_text(PATCHED.read_text(encoding='utf-8'), encoding='utf-8')
            nudge_copy.chmod(0o755)
            env = {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'NUDGE_LOCK_DIR': tmp}
            res = subprocess.run(['bash', str(nudge_copy), 'cx-test', str(msg_file)],
                                 env=env, capture_output=True, text=True, timeout=20)
            n_enters = len(enters.read_text().splitlines()) if enters.exists() else 0
            return res, n_enters

    def test_single_line_hides_shortcuts_with_warnings_only(self):
        msg = 'Capacity update (reviews reopen now); end of /home/user/project/inbox/to-alpha.md (2026-01-01T03:14:48Z).'
        pasted = '\n'.join([RULE, f'› {msg}', RULE, INFO, WARNINGS_ONLY]) + '\n'
        res, enters = self._run_nudge(msg, pasted)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(enters, 1)
        self.assertIn('sent to cx-test', res.stdout)

    def test_single_line_hides_shortcuts_with_zero_warnings(self):
        msg = 'Inbox changed. Read new inbox/to-alpha.md entries and handle pending traffic.'
        pasted = '\n'.join([RULE, f'› {msg}', RULE, INFO]) + '\n'
        res, enters = self._run_nudge(msg, pasted, initial_shortcuts='')
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(enters, 1)

    def test_wrapped_two_line_draft_verified_and_submitted(self):
        l1 = 'Wrapped test message checking how Codex 0.177.4 renders a long line inside a pane'
        l2 = 'into the composer box.'
        msg = f'{l1} {l2}'
        pasted = '\n'.join([RULE, f'› {l1}', f'  {l2}', RULE, INFO, WARNINGS_ONLY]) + '\n'
        res, enters = self._run_nudge(msg, pasted, cx_paste=len(l2) + 2, cy_paste=2)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(enters, 1)

    def test_collapsed_pasted_content_with_warnings_only(self):
        msg = 'x' * 250
        pasted = '\n'.join([RULE, '› [Pasted Content 250 chars]', RULE, INFO, WARNINGS_ONLY]) + '\n'
        res, enters = self._run_nudge(msg, pasted, cx_paste=28)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(enters, 1)

    def test_gemini_task_footer_verified_and_submitted(self):
        msg = 'Pointer line visible after return in idle > composer for Gemini verification.'
        empty = '\n'.join([RULE, '> ', RULE, '  ● [03:16:53] delegate running', RULE, GEM_FOOT, GEM_QUOTA]) + '\n'
        pasted = '\n'.join([RULE, f'> {msg}', RULE, '  ● [03:16:53] delegate running', RULE, GEM_FOOT, GEM_QUOTA]) + '\n'
        res, enters = self._run_nudge(msg, pasted, empty_cap=empty)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(enters, 1)

    def test_swallowed_first_enter_retries_and_succeeds(self):
        msg = 'Inbox changed. Read inbox/to-alpha.md now.'
        pasted = '\n'.join([RULE, f'› {msg}', RULE, INFO, WARNINGS_ONLY]) + '\n'
        res, enters = self._run_nudge(msg, pasted, enter_behavior='second')
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(enters, 2)
        self.assertIn('Enter repeated 1 times', res.stdout)

    def test_stuck_draft_exits_8_after_two_retries(self):
        msg = 'Inbox changed. Read inbox/to-alpha.md now.'
        pasted = '\n'.join([RULE, f'› {msg}', RULE, INFO, WARNINGS_ONLY]) + '\n'
        res, enters = self._run_nudge(msg, pasted, enter_behavior='never')
        self.assertEqual(res.returncode, 8, res.stdout + res.stderr)
        self.assertEqual(enters, 3)
        self.assertIn('TYPED BUT NOT SUBMITTED', res.stdout)

    def test_mismatched_draft_refuses_enter_exits_7(self):
        msg = 'Expected line'
        pasted = '\n'.join([RULE, '› FOREIGN DRAFT', RULE, INFO, WARNINGS_ONLY]) + '\n'
        res, enters = self._run_nudge(msg, pasted)
        self.assertEqual(res.returncode, 7, res.stdout + res.stderr)
        self.assertEqual(enters, 0)
        self.assertIn('could not verify the pasted draft', res.stderr)

    def test_gemini_hidden_shortcuts_short_draft_submitted(self):
        msg = 'Take task 870 per the latest inbox entry. Recheck gate and refs. One locked suite, no retry.'
        res, enters = self._run_nudge(msg, gem_frame([f'> {msg}']), empty_cap=gem_frame(['> '], GEM_MODE_EMPTY))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(enters, 1)

    def test_gemini_hidden_shortcuts_with_task_row_submitted(self):
        msg = 'Short Gemini draft with a background task row under the rule.'
        tasks = ['  ● [03:16:53] delegate running', RULE]
        res, enters = self._run_nudge(msg, gem_frame([f'> {msg}'], GEM_MODE_TASKS, tasks),
                                      empty_cap=gem_frame(['> '], GEM_MODE_TASKS_EMPTY, tasks))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(enters, 1)

    def test_gemini_hidden_shortcuts_wrapped_draft_submitted(self):
        l1 = 'Read latest block in inbox/to-beta.md now. Verify the gate before any write.'
        l2 = 'in writing to inbox/to-alpha.md.'
        msg = f'{l1} {l2}'
        res, enters = self._run_nudge(msg, gem_frame([f'> {l1}', f'  {l2}']),
                                      empty_cap=gem_frame(['> '], GEM_MODE_EMPTY),
                                      cx_paste=len(l2) + 2, cy_paste=2)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(enters, 1)

    def test_gemini_empty_prompt_without_placeholder_submitted(self):
        msg = 'Status check: reply with OK.'
        res, enters = self._run_nudge(msg, gem_frame([f'> {msg}']), empty_cap=gem_frame(['> '], GEM_MODE_EMPTY))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(enters, 1)

    def test_gemini_empty_prompt_with_placeholder_refused(self):
        msg = 'Placeholder check.'
        res, enters = self._run_nudge(msg, gem_frame([f'> {msg}']),
                                      empty_cap=gem_frame([GEM_PLACEHOLDER], GEM_MODE_EMPTY))
        self.assertEqual(res.returncode, 6, res.stdout + res.stderr)
        self.assertEqual(enters, 0)

    def test_gemini_busy_footer_refused(self):
        msg = 'Busy check.'
        busy = gem_frame(['> '], mode='esc to interrupt   auto · Gemini Example · high')
        res, enters = self._run_nudge(msg, gem_frame([f'> {msg}']), empty_cap=busy)
        self.assertEqual(res.returncode, 6, res.stdout + res.stderr)
        self.assertEqual(enters, 0)

    def test_gemini_foreign_draft_refused(self):
        msg = 'Expected Gemini line.'
        res, enters = self._run_nudge(msg, gem_frame(['> FOREIGN DRAFT']),
                                      empty_cap=gem_frame(['> '], GEM_MODE_EMPTY))
        self.assertEqual(res.returncode, 7, res.stdout + res.stderr)
        self.assertEqual(enters, 0)
        self.assertIn('could not verify the pasted draft', res.stderr)

    def test_gemini_paste_without_quota_line_refused(self):
        msg = 'Quota line missing.'
        pasted = '\n'.join([RULE, f'> {msg}', RULE, GEM_MODE]) + '\n'
        res, enters = self._run_nudge(msg, pasted, empty_cap=gem_frame(['> '], GEM_MODE_EMPTY))
        self.assertEqual(res.returncode, 7, res.stdout + res.stderr)
        self.assertEqual(enters, 0)

    def test_gemini_extra_non_task_row_refused(self):
        msg = 'Extra row present.'
        pasted = gem_frame([f'> {msg}'], extra=['  unexpected note'])
        res, enters = self._run_nudge(msg, pasted, empty_cap=gem_frame(['> '], GEM_MODE_EMPTY))
        self.assertEqual(res.returncode, 7, res.stdout + res.stderr)
        self.assertEqual(enters, 0)

    def test_gemini_ambiguous_non_gemini_footer_refused(self):
        msg = 'Ambiguous footer.'
        amb = gem_frame([f'> {msg}'], mode='                                                auto · UnknownModel · high')
        res, enters = self._run_nudge(msg, amb, empty_cap=gem_frame(['> '], GEM_MODE_EMPTY))
        self.assertEqual(res.returncode, 7, res.stdout + res.stderr)
        self.assertEqual(enters, 0)

    def test_gemini_busy_footer_post_paste_refused(self):
        msg = 'Busy after paste.'
        busy = gem_frame([f'> {msg}'], mode='esc to interrupt   auto · Gemini Example · high')
        res, enters = self._run_nudge(msg, busy, empty_cap=gem_frame(['> '], GEM_MODE_EMPTY))
        self.assertEqual(res.returncode, 7, res.stdout + res.stderr)
        self.assertEqual(enters, 0)
        self.assertIn('could not verify the pasted draft', res.stderr)

    def test_gemini_empty_without_shortcuts_refused(self):
        msg = 'Empty hidden shortcuts.'
        res, enters = self._run_nudge(msg, gem_frame([f'> {msg}']), empty_cap=gem_frame(['> '], GEM_MODE))
        self.assertEqual(res.returncode, 6, res.stdout + res.stderr)
        self.assertEqual(enters, 0)


if __name__ == '__main__':
    unittest.main()
