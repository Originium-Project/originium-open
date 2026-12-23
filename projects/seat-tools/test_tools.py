"""Tests for inbox-wait.sh, timed-nudge.sh and swarm-run.sh (temporary HOME / SEAT_HOME, no real tmux)."""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


class ToolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / 'home'
        self.seat = self.tmp / 'seat'
        self.locks = self.tmp / 'locks'
        self.home.mkdir()
        self.env = {**os.environ, 'HOME': str(self.home), 'SEAT_HOME': str(self.seat),
                    'NUDGE_LOCK_DIR': str(self.locks), 'XDG_RUNTIME_DIR': str(self.tmp),
                    'INBOX_POLL_S': '1'}
        self.addCleanup(self._tmp.cleanup)

    def run_tool(self, *args, env=None, timeout=30):
        return subprocess.run(['bash', *map(str, args)], env=env or self.env,
                              capture_output=True, text=True, timeout=timeout)

    def make_inbox(self, name='alpha'):
        (self.seat / 'inbox').mkdir(parents=True)
        f = self.seat / 'inbox' / f'to-{name}.md'
        f.write_text('hello\n')
        os.utime(f, (1000, 1000))
        return f

    def test_inbox_wait_no_inbox_exits_2(self):
        res = self.run_tool(HERE / 'inbox-wait.sh', 'alpha', 5)
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn('no inbox', res.stderr)

    def test_inbox_wait_returns_on_change(self):
        f = self.make_inbox()
        p = subprocess.Popen(['bash', str(HERE / 'inbox-wait.sh'), 'alpha', '30'], env=self.env,
                             stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.kill)
        time.sleep(0.5)
        os.utime(f, (2000, 2000))
        out, _ = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 0)
        self.assertIn('INBOX CHANGED', out)
        self.assertTrue((self.seat / 'heartbeat' / 'alpha').exists())

    def test_inbox_wait_times_out(self):
        self.make_inbox()
        res = self.run_tool(HERE / 'inbox-wait.sh', 'alpha', 1)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('no change in 1s', res.stdout)

    def test_timed_nudge_refuses_long_message(self):
        msg = self.tmp / 'msg.txt'
        msg.write_text('x' * 301 + '\n')
        res = self.run_tool(HERE / 'timed-nudge.sh', 'alpha', msg, 1, 0)
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn('exceeds 300 characters', res.stderr)

    def _fake_bin(self):
        b = self.tmp / 'fakebin'
        b.mkdir()
        # fake systemd-run: skip its options up to "--", then run the rest
        (b / 'systemd-run').write_text('#!/usr/bin/env bash\nwhile [ "$1" != -- ]; do shift; done; shift; exec "$@"\n')
        (b / 'nice').write_text('#!/usr/bin/env bash\nshift 2; exec "$@"\n')
        for n in ('systemd-run', 'nice'):
            (b / n).chmod(0o755)
        return b

    def test_swarm_run_refuses_below_memory_floor(self):
        env = {**self.env, 'SWARM_MIN_GB': '999999'}
        res = self.run_tool(HERE / 'swarm-run.sh', 'true', env=env)
        self.assertEqual(res.returncode, 75, res.stderr)
        self.assertIn('not starting', res.stderr)

    def test_swarm_run_passes_exit_code(self):
        b = self._fake_bin()
        env = {**self.env, 'PATH': f'{b}:{os.environ["PATH"]}', 'SWARM_MIN_GB': '0', 'SWARM_SEAT': 'alpha'}
        res = self.run_tool(HERE / 'swarm-run.sh', 'bash', '-c', 'exit 7', env=env)
        self.assertEqual(res.returncode, 7, res.stderr)
        log = (self.locks / 'swarm-slots' / 'log.tsv').read_text()
        self.assertIn('rc=7', log)
        self.assertIn('alpha', log)


if __name__ == '__main__':
    unittest.main()
