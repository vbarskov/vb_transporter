from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from transporter.release_build import build_release


class ReleaseBuildTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.artifact = self.root / 'build' / 'production release.aab'
        self.artifact.parent.mkdir()
        self.app = {
            'artifact': 'build/production release.aab',
            'versionName': '0.1.3',
            'versionCode': 17,
            'build': {'argv': ['./scripts/build-release', '--artifact', '{artifact}',
                               '--version={version}', '--code', '{versionCode}']},
        }

    @patch('transporter.release_build.subprocess.run')
    def test_runs_configured_argv_and_accepts_fresh_artifact(self, run):
        self.artifact.write_bytes(b'old release')

        def finish(*args, **kwargs):
            self.artifact.write_bytes(b'new release')
            return subprocess.CompletedProcess(args[0], 0)

        run.side_effect = finish
        self.assertEqual(build_release('google', self.app, self.root), self.artifact)
        self.assertEqual(run.call_args.args[0], ['./scripts/build-release', '--artifact', str(self.artifact),
                                                '--version=0.1.3', '--code', '17'])
        self.assertEqual(run.call_args.kwargs['cwd'], self.root)
        self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
        self.assertFalse(run.call_args.kwargs.get('shell', False))

    @patch('transporter.release_build.subprocess.run')
    def test_missing_recipe_does_not_run_guessed_command(self, run):
        self.app.pop('build')
        with self.assertRaisesRegex(ValueError, 'platforms.google.build.argv'):
            build_release('google', self.app, self.root)
        run.assert_not_called()

    @patch('transporter.release_build.subprocess.run')
    def test_refuses_shell_string_missing_input_and_out_of_scope_output(self, run):
        for overrides in (
            {'build': {'argv': './gradlew bundleRelease && jarsigner'}},
            {'versionCode': None},
            {'artifact': '../release.aab'},
            {'artifact': 'build/release.apk'},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                build_release('google', {**self.app, **overrides}, self.root)
        run.assert_not_called()

    @patch('transporter.release_build.subprocess.run')
    def test_successful_no_op_keeps_old_artifact_out_of_release(self, run):
        self.artifact.write_bytes(b'old release')
        run.return_value = subprocess.CompletedProcess([], 0)
        with self.assertRaisesRegex(ValueError, 'unchanged'):
            build_release('google', self.app, self.root)

    @patch('transporter.release_build.subprocess.run')
    def test_failed_build_keeps_artifact_out_of_release(self, run):
        self.artifact.write_bytes(b'old release')
        run.return_value = subprocess.CompletedProcess([], 6)
        with self.assertRaisesRegex(ValueError, 'exit code 6'):
            build_release('google', self.app, self.root)

    @patch('transporter.release_build.subprocess.run')
    def test_apple_build_number_is_used_for_ipa_recipe(self, run):
        output = self.root / 'build' / 'Orchard.ipa'
        app = {'artifact': 'build/Orchard.ipa', 'buildNumber': '9.5',
               'build': {'argv': ['xcode-release', 'CURRENT_PROJECT_VERSION={buildNumber}']}}

        def finish(*args, **kwargs):
            output.write_bytes(b'signed ipa')
            return subprocess.CompletedProcess(args[0], 0)

        run.side_effect = finish
        self.assertEqual(build_release('apple', app, self.root), output)
        self.assertEqual(run.call_args.args[0], ['xcode-release', 'CURRENT_PROJECT_VERSION=9.5'])
