import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from transporter.cli import dispatch, main, parser


class AccountWorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.project = self.base / 'project'
        self.project.mkdir()
        self.accounts = self.base / 'accounts'
        self.accounts.mkdir()
        env = patch.dict(os.environ, {'VB_TRANSPORTER_ACCOUNTS_DIR': str(self.accounts)}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.manifest_path = self.project / 'distribution.json'
        self.manifest = {'schemaVersion': 1, 'product': {'name': 'Speeka'}, 'platforms': {
            'apple': {'bundleId': 'example.speeka', 'account': 'apple-team'},
            'google': {'packageName': 'example.speeka', 'account': 'play-team'},
        }}
        self.write_manifest()

    def write_manifest(self):
        self.manifest_path.write_text(json.dumps(self.manifest))

    def credential_file(self, name):
        path = self.base / name
        path.write_text('fixture')
        return str(path)

    def apple_credentials(self, name):
        return {'issuerId': '00000000-0000-4000-8000-000000000001', 'keyId': 'A000000001',
                'keyPath': self.credential_file(name + '.p8')}

    def google_credentials(self, name):
        return {'serviceAccountPath': self.credential_file(name + '.json')}

    def profile(self, name, **credentials):
        path = self.accounts / (name + '.json')
        path.write_text(json.dumps(credentials))
        return path

    def command(self, *args):
        return dispatch(parser().parse_args(list(args)))

    def connect(self, *args):
        return self.command('connect', '--manifest', str(self.manifest_path), *args)

    def assert_managed_apple_key(self, name, credentials, source_credentials):
        source = Path(source_credentials['keyPath'])
        managed = Path(credentials['keyPath'])
        self.assertEqual(managed.parent, self.accounts / 'keys' / name)
        self.assertEqual(managed.suffix, '.p8')
        self.assertNotEqual(managed, source)
        self.assertEqual(managed.read_bytes(), source.read_bytes())
        self.assertEqual(credentials, {**source_credentials, 'keyPath': str(managed)})
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(managed.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(managed.parent.stat().st_mode), 0o700)

    def test_account_setup_updates_one_store_and_lists_only_names(self):
        old_apple = self.apple_credentials('old')
        review_contact = {'demoAccountPassword': 'fixture-not-for-output'}
        google = self.google_credentials('team')
        profile = self.profile('team', apple={**old_apple, 'reviewContact': review_contact}, google=google)
        new_apple = self.apple_credentials('new')
        new_key = Path(new_apple['keyPath'])
        original_bytes = b'fixture\r\n'
        new_key.write_bytes(original_bytes)
        result = self.command('account', 'set', 'team', '--store', 'apple',
                              '--issuer-id', new_apple['issuerId'], '--key-id', new_apple['keyId'],
                              '--key-path', new_apple['keyPath'])
        self.assertEqual(set(result), {'status', 'name', 'store'})
        self.assertEqual(result['name'], 'team')
        self.assertEqual(result['store'], 'apple')
        saved = json.loads(profile.read_text())
        self.assertEqual(saved['google'], google)
        self.assert_managed_apple_key('team', saved['apple'], {**new_apple, 'reviewContact': review_contact})
        self.assertEqual(new_key.read_bytes(), original_bytes)
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(profile.stat().st_mode), 0o600)

        other_google = self.google_credentials('other')
        self.command('account', 'set', 'other', '--store', 'google',
                     '--service-account-path', other_google['serviceAccountPath'])
        self.assertEqual(json.loads((self.accounts / 'other.json').read_text()), {'google': other_google})
        self.assertEqual(self.command('account', 'list')['accounts'], [
            {'name': 'other', 'stores': ['google']}, {'name': 'team', 'stores': ['apple', 'google']},
        ])

    def test_bad_setup_leaves_existing_profile_intact(self):
        profile = self.profile('team', apple=self.apple_credentials('current'))
        original = profile.read_bytes()
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            status = main(['account', 'set', 'team', '--store', 'apple', '--issuer-id',
                           '00000000-0000-4000-8000-000000000001', '--key-id', 'A000000002',
                           '--key-path', str(self.base / 'missing.p8')])
        self.assertEqual(status, 2)
        self.assertNotIn('A000000002', errors.getvalue())
        self.assertEqual(profile.read_bytes(), original)

    def test_interactive_setup_binds_apple_only_and_keeps_credentials_private(self):
        app = self.manifest['platforms']['apple']
        app.pop('account')
        app.update(appId='1234567890', locales={'ru': {'name': 'Speeka'}})
        self.write_manifest()
        apple = self.apple_credentials('chosen')
        team_id = 'T000000001'
        responses = [apple['issuerId'], apple['keyId'], team_id, apple['keyPath']]
        with patch('builtins.input', side_effect=responses) as prompt, \
                contextlib.redirect_stderr(io.StringIO()), patch('transporter.cli.adapter') as adapter:
            result = self.command('account', 'setup', 'chosen', '--manifest', str(self.manifest_path))
        self.assertEqual(prompt.call_count, len(responses))
        adapter.assert_not_called()

        profile = self.accounts / 'chosen.json'
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(profile.stat().st_mode), 0o600)
        saved = json.loads(profile.read_text())
        self.assertEqual(set(saved), {'apple'})
        self.assert_managed_apple_key('chosen', saved['apple'], {**apple, 'teamId': team_id})
        app['account'] = 'chosen'
        self.assertEqual(json.loads(self.manifest_path.read_text()), self.manifest)
        public_report = json.dumps(result) + self.manifest_path.read_text()
        for value in [*responses, saved['apple']['keyPath']]:
            self.assertNotIn(value, public_report)

    def test_interactive_setup_uses_download_default_and_checks_saved_binding(self):
        app = self.manifest['platforms']['apple']
        app.pop('account')
        self.write_manifest()
        apple = self.apple_credentials('download-path')
        downloads = self.base / 'Downloads'
        downloads.mkdir()
        downloaded_key = downloads / f"AuthKey_{apple['keyId']}.p8"
        Path(apple['keyPath']).rename(downloaded_key)
        apple['keyPath'] = str(downloaded_key)
        app_id = '1234567890'
        responses = [apple['issuerId'], apple['keyId'], '', '', app_id]

        def verify_bound_app(store, action, manifest, root, credentials):
            self.assertEqual((store, action, root), ('apple', 'connect', self.project))
            self.assert_managed_apple_key('downloaded', credentials, apple)
            self.assertEqual(manifest['platforms']['apple']['account'], 'downloaded')
            self.assertEqual(manifest['platforms']['apple']['appId'], app_id)
            self.assertEqual(json.loads(self.manifest_path.read_text()), manifest)
            self.assertEqual(json.loads((self.accounts / 'downloaded.json').read_text()), {'apple': credentials})
            return {'status': 'verified'}

        with patch.object(Path, 'home', return_value=self.base), \
                patch('builtins.input', side_effect=responses), \
                contextlib.redirect_stderr(io.StringIO()), \
                patch('transporter.cli.adapter', side_effect=verify_bound_app) as adapter:
            self.command('account', 'setup', 'downloaded', '--manifest', str(self.manifest_path), '--check')
        adapter.assert_called_once()
        stored_credentials = adapter.call_args.args[4]
        original_bytes = downloaded_key.read_bytes()
        downloaded_key.unlink()
        with patch('transporter.cli.adapter', return_value={'status': 'verified'}) as adapter:
            result = self.connect('--store', 'apple')
        self.assertEqual(result['stores']['apple']['status'], 'verified')
        self.assertEqual(adapter.call_args.args[4], stored_credentials)
        self.assertEqual(Path(stored_credentials['keyPath']).read_bytes(), original_bytes)

    def test_interactive_setup_bad_input_and_eof_leave_existing_files_intact(self):
        self.manifest['platforms']['apple'].update(appId='1234567890', account='current')
        self.write_manifest()
        apple = self.apple_credentials('current')
        profile = self.profile('current', apple=apple)
        original_profile = profile.read_bytes()
        original_manifest = self.manifest_path.read_bytes()
        responses = {
            'invalid issuer': ['not-an-issuer', apple['keyId'], '', apple['keyPath'], EOFError],
            'missing p8': [apple['issuerId'], apple['keyId'], '', str(self.base / 'missing.p8'), EOFError],
            'end of input': [apple['issuerId'], apple['keyId'], EOFError],
        }
        for problem, inputs in responses.items():
            with self.subTest(problem=problem), patch('builtins.input', side_effect=inputs), \
                    contextlib.redirect_stderr(io.StringIO()), patch('transporter.cli.adapter') as adapter:
                status = main(['account', 'setup', 'current', '--manifest', str(self.manifest_path)])
                self.assertEqual(status, 2)
                self.assertEqual(profile.read_bytes(), original_profile)
                self.assertEqual(self.manifest_path.read_bytes(), original_manifest)
                adapter.assert_not_called()

    def test_standalone_interactive_setup_does_not_read_or_update_a_product_manifest(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.project)
        malformed_manifest = b'malformed distribution.json\n'
        self.manifest_path.write_bytes(malformed_manifest)
        apple = self.apple_credentials('standalone')
        responses = [apple['issuerId'], apple['keyId'], '', apple['keyPath']]

        with patch('builtins.input', side_effect=responses) as prompt, \
                contextlib.redirect_stderr(io.StringIO()), patch('transporter.cli.adapter') as adapter:
            result = self.command('account', 'setup', 'standalone')

        self.assertEqual(result['status'], 'configured')
        self.assertEqual(prompt.call_count, len(responses))
        saved = json.loads((self.accounts / 'standalone.json').read_text())
        self.assertEqual(set(saved), {'apple'})
        self.assert_managed_apple_key('standalone', saved['apple'], apple)
        self.assertEqual(self.manifest_path.read_bytes(), malformed_manifest)
        adapter.assert_not_called()

    def test_standalone_interactive_setup_requires_manifest_for_check_before_prompting(self):
        errors = io.StringIO()
        with patch('builtins.input') as prompt, contextlib.redirect_stderr(errors), \
                patch('transporter.cli.adapter') as adapter:
            result = main(['account', 'setup', 'standalone', '--check'])

        self.assertEqual(result, 2)
        self.assertIn('--check requires --manifest', errors.getvalue())
        self.assertFalse(any(self.accounts.iterdir()))
        prompt.assert_not_called()
        adapter.assert_not_called()

    def test_connect_resolves_each_store_independently(self):
        apple = self.apple_credentials('app-store')
        google = self.google_credentials('play-store')
        self.profile('apple-team', apple=apple, google=self.google_credentials('unused-google'))
        self.profile('play-team', google=google, apple=self.apple_credentials('unused-apple'))
        with patch('transporter.cli.adapter', return_value={'status': 'verified'}) as adapter:
            result = self.connect()
        self.assertEqual({name: row['status'] for name, row in result['stores'].items()},
                         {'apple': 'verified', 'google': 'verified'})
        self.assertEqual([(call.args[0], call.args[4]) for call in adapter.call_args_list],
                         [('apple', apple), ('google', google)])

    def test_selection_precedence_and_legacy_compatibility(self):
        manifest_apple = self.apple_credentials('bound')
        override_apple = self.apple_credentials('override')
        explicit_apple = self.apple_credentials('explicit')
        legacy_apple = self.apple_credentials('legacy')
        env_apple = self.apple_credentials('env')
        self.profile('apple-team', apple=manifest_apple)
        self.profile('override', apple=override_apple)
        explicit_profile = self.profile('explicit', apple=explicit_apple)
        legacy_profile = self.profile('legacy', apple=legacy_apple)
        with patch.dict(os.environ, {'VB_TRANSPORTER_PROFILE': str(legacy_profile),
                                      'ASC_ISSUER_ID': env_apple['issuerId'],
                                      'ASC_KEY_ID': env_apple['keyId'],
                                      'ASC_KEY_PATH': env_apple['keyPath']}), \
                patch('transporter.cli.adapter', return_value={'status': 'verified'}) as adapter:
            for args, expected in [((), manifest_apple), (('--account', 'override'), override_apple),
                                   (('--profile', str(explicit_profile)), explicit_apple)]:
                with self.subTest(args=args):
                    self.connect('--store', 'apple', *args)
                    self.assertEqual(adapter.call_args.args[4], expected)
            self.manifest['platforms']['apple'].pop('account')
            self.write_manifest()
            self.connect('--store', 'apple')
            self.assertEqual(adapter.call_args.args[4], legacy_apple)
            del os.environ['VB_TRANSPORTER_PROFILE']
            self.connect('--store', 'apple')
            self.assertEqual(adapter.call_args.args[4], env_apple)

    def test_selector_options_are_mutually_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            self.connect('--account', 'override', '--profile', str(self.accounts / 'old.json'))
        self.assertEqual(error.exception.code, 2)

    def test_missing_named_credentials_are_not_inherited_and_other_store_still_connects(self):
        credentials = self.apple_credentials('fallback')
        self.profile('apple-team', apple={'issuerId': credentials['issuerId']})
        self.profile('play-team', google=self.google_credentials('bound'))
        with patch.dict(os.environ, {'ASC_KEY_ID': credentials['keyId'], 'ASC_KEY_PATH': credentials['keyPath']}), \
                patch('transporter.cli.adapter', return_value={'status': 'verified'}) as adapter:
            result = self.connect()
        self.assertEqual(result['stores']['apple']['status'], 'blocked')
        self.assertEqual(result['stores']['google']['status'], 'verified')
        self.assertEqual([call.args[0] for call in adapter.call_args_list], ['google'])

    def test_unknown_or_invalid_account_stops_before_adapter(self):
        with patch('transporter.cli.adapter') as adapter:
            for name in ('missing', '../outside', str(self.base / 'outside.json')):
                with self.subTest(account=name):
                    result = self.connect('--store', 'apple', '--account', name)
                    self.assertEqual(result['stores']['apple']['status'], 'blocked')
        adapter.assert_not_called()

    def test_named_profile_and_keys_must_stay_outside_project(self):
        key = self.project / 'credential.p8'
        key.write_text('fixture')
        self.profile('apple-team', apple={**self.apple_credentials('valid'), 'keyPath': str(key)})
        with patch('transporter.cli.adapter') as adapter:
            result = self.connect('--store', 'apple')
            self.assertEqual(result['stores']['apple']['status'], 'blocked')

            project_profile = self.project / 'apple-team.json'
            project_profile.write_text(json.dumps({'apple': self.apple_credentials('outside-key')}))
            with patch.dict(os.environ, {'VB_TRANSPORTER_ACCOUNTS_DIR': str(self.project)}):
                result = self.connect('--store', 'apple')
            self.assertEqual(result['stores']['apple']['status'], 'blocked')
        adapter.assert_not_called()
