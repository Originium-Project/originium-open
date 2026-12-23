import contextlib
import io
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_merge_check_authorship import mc


class HookStaleness(unittest.TestCase):
    upstream = b'#!/bin/sh\r\n# origin/main\r\n'
    older = b'#!/bin/sh\n# older local HEAD\n'

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.repo = self.home / 'projects' / 'console'
        self.repo.mkdir(parents=True)
        env = mock.patch.dict(os.environ, {
            'HOME': str(self.home), 'PATH': os.environ['PATH'],
            'MERGE_GATE_HOOK_REPO': str(self.repo), 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_ALLOW_PROTOCOL': '',
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.git('init', '--quiet', '--template=', '--initial-branch=main')
        self.git('config', 'user.name', 'Hook Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'core.autocrlf', 'false')
        source = self.repo / '.githooks' / 'pre-push'
        source.parent.mkdir()
        source.write_bytes(self.older)
        self.git('add', '.githooks/pre-push')
        self.git('commit', '--quiet', '-m', 'older local main')
        self.git('checkout', '--quiet', '-b', 'upstream-fixture')
        source.write_bytes(self.upstream)
        self.git('commit', '--quiet', '-am', 'origin main')
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.git('checkout', '--quiet', 'main')

    def git(self, *args):
        return subprocess.run(('git', *args), cwd=self.repo, check=True, capture_output=True).stdout

    def install_fixture_hook(self, hooks_dir, data):
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook = hooks_dir / 'pre-push'
        hook.write_bytes(data)
        hook.chmod(0o755)
        return hook

    def test_default_hook_compares_origin_main_bytes_while_head_is_behind(self):
        hook = self.install_fixture_hook(self.repo / '.git' / 'hooks', self.upstream)
        self.assertEqual(self.git('rev-list', '--count', 'HEAD..refs/remotes/origin/main'), b'1\n')
        self.assertEqual(mc.pre_push_hook_status(self.repo), 'current')
        hook.write_bytes(self.upstream.replace(b'\r\n', b'\n'))
        self.assertEqual(mc.pre_push_hook_status(self.repo), 'stale')
        hook.write_bytes(self.older)
        self.assertEqual(mc.pre_push_hook_status(self.repo), 'stale')

    def test_relative_and_absolute_hooks_path_override_default(self):
        self.install_fixture_hook(self.repo / '.git' / 'hooks', self.older)
        for config_path in ('relative hooks', str(self.home / 'absolute hooks')):
            with self.subTest(hooks_path=config_path):
                self.git('config', 'core.hooksPath', config_path)
                hook = self.install_fixture_hook(self.repo / config_path, self.upstream)
                self.assertEqual(mc.pre_push_hook_status(self.repo), 'current')
                hook.unlink()
                self.assertEqual(mc.pre_push_hook_status(self.repo), 'hook-unavailable')

    def test_shared_hook_symlink_and_bounded_comparison(self):
        shared = self.home / 'shared-pre-push'
        hook = self.repo / '.git' / 'hooks' / 'pre-push'
        hook.parent.mkdir(exist_ok=True)
        hook.symlink_to(shared)
        fdopen = os.fdopen

        @contextlib.contextmanager
        def observe_read(*args, **kwargs):
            with fdopen(*args, **kwargs) as stream:
                observed = mock.Mock(wraps=stream)
                yield observed
                observed.read.assert_called_once_with(len(self.upstream) + 1)

        for suffix, status in ((b'', 'current'), (b'x' * 8192, 'stale')):
            with self.subTest(status=status):
                shared.write_bytes(self.upstream + suffix)
                with mock.patch.object(mc.os, 'fdopen', observe_read):
                    self.assertEqual(mc.pre_push_hook_status(self.repo), status)

    def test_sensitive_resolved_basenames_are_never_opened(self):
        hook = self.repo / '.git' / 'hooks' / 'pre-push'
        shared = self.home / 'shared-hook'
        hook.parent.mkdir(exist_ok=True)
        hook.symlink_to(shared)
        for name in ('my.SeCrEt-copy', 'apiKEY.txt', 'local-TOKEN'):
            with self.subTest(name=name):
                target = self.home / name
                target.write_bytes(self.upstream)
                shared.symlink_to(target)
                with mock.patch.object(mc, '_open_resolved_hook') as open_hook:
                    self.assertEqual(mc.pre_push_hook_status(self.repo), 'hook-unavailable')
                    open_hook.assert_not_called()
                shared.unlink()

    def test_symlink_substitutions_after_resolution_are_never_read(self):
        shared = self.home / 'shared'
        shared.mkdir()
        target = shared / 'shared-hook'
        hook = self.repo / '.git' / 'hooks' / 'pre-push'
        hook.parent.mkdir(exist_ok=True)
        hook.symlink_to(target)
        replacement = self.home / 'fixture-token'
        replacement.write_bytes(self.upstream)
        open_hook = mc._open_resolved_hook

        for component in (target, shared):
            with self.subTest(component=component):
                target.write_bytes(self.upstream)

                def substitute(path):
                    self.assertEqual(path, os.fsencode(target))
                    if component == shared:
                        shared.rename(self.home / 'moved')
                        shared.symlink_to(self.home / 'moved')
                    else:
                        target.unlink()
                        target.symlink_to(replacement)
                    return open_hook(path)

                with mock.patch.object(mc, '_open_resolved_hook', substitute), \
                        mock.patch.object(mc.os, 'fdopen') as stream:
                    self.assertEqual(mc.pre_push_hook_status(self.repo), 'hook-unavailable')
                    stream.assert_not_called()
                target.unlink()

    def test_unavailable_repository_ref_and_blob(self):
        self.install_fixture_hook(self.repo / '.git' / 'hooks', self.upstream)
        for invalid_repo in (self.home / 'missing', self.home, self.repo / '.githooks'):
            self.assertEqual(mc.pre_push_hook_status(invalid_repo), 'repository-unavailable')
        self.git('update-ref', '-d', 'refs/remotes/origin/main')
        self.git('branch', 'refs/remotes/origin/main', 'upstream-fixture')
        self.assertEqual(mc.pre_push_hook_status(self.repo), 'reference-unavailable')
        self.git('rm', '--quiet', '.githooks/pre-push')
        self.git('commit', '--quiet', '-m', 'no tracked hook')
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.assertEqual(mc.pre_push_hook_status(self.repo), 'reference-unavailable')

    def test_missing_promisor_blob_uses_only_local_git(self):
        self.install_fixture_hook(self.repo / '.git' / 'hooks', self.upstream)
        self.git('config', 'remote.origin.url', 'https://example.invalid/never-fetch')
        self.git('config', 'remote.origin.promisor', 'true')
        self.git('config', 'remote.origin.partialclonefilter', 'blob:none')
        blob = self.git('rev-parse', 'refs/remotes/origin/main:.githooks/pre-push').strip().decode()
        (self.repo / '.git' / 'objects' / blob[:2] / blob[2:]).unlink()
        with mock.patch.object(mc.subprocess, 'run', wraps=subprocess.run) as run:
            self.assertEqual(mc.pre_push_hook_status(self.repo), 'reference-unavailable')
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual([argv[4] for argv in commands], ['rev-parse', 'show-ref', 'cat-file'])
        for argv in commands:
            self.assertEqual(argv[:4], ('git', '--no-lazy-fetch', '--no-replace-objects',
                                        '--no-optional-locks'))

    def test_oversized_upstream_metadata_skips_blob_and_preserves_gate(self):
        self.install_fixture_hook(self.repo / '.git' / 'hooks', self.older)
        upstream = self.git('rev-parse', 'refs/remotes/origin/main').strip()
        run = subprocess.run

        def report_oversized_blob(argv, **kwargs):
            if argv[4:5] == ('cat-file',):
                self.assertEqual(argv[5:], ('--batch-check=%(objecttype) %(objectsize)',))
                self.assertEqual(kwargs['input'], upstream + b':.githooks/pre-push\n')
                return subprocess.CompletedProcess(
                    argv, 0, b'blob %d\n' % (mc.PRE_PUSH_HOOK_MAX_BYTES + 1))
            return run(argv, **kwargs)

        with contextlib.redirect_stdout(io.StringIO()) as baseline:
            expected_code = mc.main([])
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(mc.subprocess, 'run', side_effect=report_oversized_blob) as git_run, \
                mock.patch.object(sys, 'argv', [mc.__file__]), contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            self.assertEqual(mc.cli(self.repo), expected_code)
        self.assertEqual([call.args[0][4] for call in git_run.call_args_list],
                         ['rev-parse', 'show-ref', 'cat-file'])
        self.assertEqual(stdout.getvalue(), baseline.getvalue())
        self.assertEqual(stderr.getvalue(), '')

    def test_script_entry_point_warns_once_and_preserves_stdout_and_exit(self):
        with mock.patch.object(mc, 'pre_push_hook_status') as probe, contextlib.redirect_stdout(io.StringIO()) as baseline:
            expected_code = mc.main([])
        probe.assert_not_called()
        hook = self.install_fixture_hook(self.repo / '.git' / 'hooks', self.older)
        for data, warn in ((self.older, True), (self.upstream, False), (None, False)):
            with self.subTest(data=data):
                if data is None:
                    hook.unlink()
                else:
                    hook.write_bytes(data)
                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch.object(sys, 'argv', [mc.__file__]), contextlib.redirect_stdout(stdout), \
                        contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as exiting:
                    runpy.run_path(mc.__file__, run_name='__main__')
                self.assertEqual((exiting.exception.code, stdout.getvalue()),
                                 (expected_code, baseline.getvalue()))
                expected = ['WARNING: the tracked pre-push hook differs from local origin/main.']
                self.assertEqual(stderr.getvalue().splitlines(), expected if warn else [])

    def test_hook_comparison_skipped_without_hook_repo(self):
        with mock.patch.dict(os.environ), mock.patch.object(mc, 'pre_push_hook_status') as probe, \
                mock.patch.object(mc, 'main', return_value=0):
            os.environ.pop('MERGE_GATE_HOOK_REPO')
            self.assertEqual(mc.cli(), 0)
        probe.assert_not_called()


if __name__ == '__main__':
    unittest.main()
