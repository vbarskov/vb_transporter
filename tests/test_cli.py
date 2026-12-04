import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from transporter.cli import dispatch, parser, run_stores


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.project = self.base / 'product'
        self.project.mkdir()
        self.manifest = {'schemaVersion': 1, 'product': {'name': 'Orchard'}, 'platforms': {
            'apple': {'bundleId': 'example.orchard.ios'}, 'google': {'packageName': 'example.orchard'}}}
        self.path = self.project / 'distribution.json'
        self.path.write_text(json.dumps(self.manifest))

    def command(self, *args):
        return dispatch(parser().parse_args(list(args)))

    def test_init_preserves_existing_file(self):
        before = self.path.read_bytes()
        with self.assertRaises(FileExistsError):
            self.command('init', '--project', str(self.project))
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_credentials_reports_each_store(self):
        with patch.dict(os.environ, {}, clear=True):
            result = self.command('connect', '--manifest', str(self.path))
        self.assertTrue(all(s['status'] == 'blocked' for s in result['stores'].values()))
        self.assertIn('keyPath', str(result['stores']['apple']))
        self.assertIn('serviceAccountPath', str(result['stores']['google']))

    def test_store_selection_does_not_widen_scope(self):
        calls = []
        def fake(store, action, manifest, root, credentials):
            calls.append((store, action))
            return {'status': 'planned'}
        with patch('transporter.cli.adapter', fake):
            self.command('plan', '--manifest', str(self.path), '--store', 'google')
        self.assertEqual(calls, [('google', 'plan')])

    def test_verify_for_review_uses_readiness_for_only_the_selected_store(self):
        with patch('transporter.cli.credentials_for', return_value={}), \
                patch('transporter.cli.adapter', return_value={'status': 'verified'}) as adapter:
            self.command('verify', '--for-review', '--manifest', str(self.path), '--store', 'apple')
        adapter.assert_called_once_with('apple', 'readiness', self.manifest, self.project.resolve(), {})

    def test_normal_verify_still_compares_manifest(self):
        with patch('transporter.cli.credentials_for', return_value={}), \
                patch('transporter.cli.adapter', return_value={'status': 'verified'}) as adapter:
            self.command('verify', '--manifest', str(self.path), '--store', 'google')
        adapter.assert_called_once_with('google', 'verify', self.manifest, self.project.resolve(), {})

    def test_review_receipt_saves_report_without_overwriting_an_existing_file(self):
        receipt = self.project / 'review.json'
        args = ('verify', '--for-review', '--receipt', str(receipt), '--manifest', str(self.path),
                '--store', 'apple')
        result = {'status': 'verified', 'reviewSubmission': {'id': 'example-review', 'state': 'IN_REVIEW'}}
        with patch('transporter.cli.credentials_for', return_value={}), \
                patch('transporter.cli.adapter', return_value=result):
            report = self.command(*args)
            self.assertEqual(json.loads(receipt.read_text()), report)
            with self.assertRaises(FileExistsError):
                self.command(*args)
        self.assertEqual(json.loads(receipt.read_text()), report)

    def test_reject_secret_in_manifest_without_echo(self):
        self.manifest['platforms']['apple']['access_token'] = 'secret-sentinel'
        self.path.write_text(json.dumps(self.manifest))
        with self.assertRaises(ValueError) as raised:
            self.command('plan', '--manifest', str(self.path))
        self.assertNotIn('secret-sentinel', str(raised.exception))

    def test_failure_of_one_store_does_not_cancel_another(self):
        def fake(store, *args):
            if store == 'apple':
                raise ValueError('Store has no matching app')
            return {'status': 'planned'}
        with patch('transporter.cli.adapter', fake):
            results = self.command('plan', '--manifest', str(self.path))
        self.assertEqual(results['stores']['apple']['status'], 'blocked')
        self.assertEqual(results['stores']['google']['status'], 'planned')

    def test_offline_plan_does_not_open_credentials(self):
        with patch.dict(os.environ, {'VB_TRANSPORTER_PROFILE':'missing.json'}), patch('transporter.cli.adapter', return_value={'status':'planned'}):
            result = self.command('plan', '--manifest', str(self.path))
        self.assertEqual(result['stores']['apple']['status'], 'planned')

    def test_release_draft_uses_requested_version_and_build_without_rewriting_manifest(self):
        google_spec = self.manifest['platforms']['google']
        google_spec.update(versionName='0.1.2', versionCode=14, releaseName='0.1.2 (14)')
        self.path.write_text(json.dumps(self.manifest))
        before = self.path.read_bytes()
        receipt = self.project / 'draft.json'
        with patch('transporter.cli.store_credentials', return_value={}), \
                patch('transporter.google.draft', create=True, return_value={'status': 'draft'}) as draft:
            result = self.command('release-draft', '--store', 'google', '--manifest', str(self.path),
                                  '--version', '0.1.3', '--version-code', '17', '--aab', 'new.aab',
                                  '--receipt', str(receipt))
        draft.assert_called_once_with({'packageName': 'example.orchard', 'version': '0.1.3',
                                       'versionName': '0.1.3', 'versionCode': 17,
                                       'releaseName': '0.1.3', 'artifact': 'new.aab'},
                                      self.project.resolve(), {}, allow_automatic_review=False)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(json.loads(receipt.read_text()), result)
        self.assertEqual(result['stores']['google']['status'], 'draft')

    def test_release_draft_runs_only_the_requested_build_before_contacting_the_store(self):
        artifact = self.project.resolve() / 'out' / 'app.aab'
        calls = []

        def fake_build(store, app, root):
            calls.append(('build', store, app['versionCode']))
            return artifact

        def fake_draft(app, root, credentials, *, allow_automatic_review):
            calls.append(('draft', app['artifact'], allow_automatic_review))
            return {'status': 'draft'}

        with patch('transporter.cli.store_credentials', return_value={}), \
                patch('transporter.cli.build_release', create=True, side_effect=fake_build), \
                patch('transporter.google.draft', create=True, side_effect=fake_draft):
            self.command('release-draft', '--manifest', str(self.path), '--store', 'google', '--version', '0.1.3',
                         '--version-code', '17', '--build', '--allow-automatic-review')
        self.assertEqual(calls, [('build', 'google', 17), ('draft', 'out/app.aab', True)])

    def test_release_draft_processes_each_store_independently(self):
        blocked = {'status': 'blocked', 'requiresAutomaticReviewApproval': True}
        with patch('transporter.cli.store_credentials', return_value={}), \
                patch('transporter.google.draft', create=True, return_value=blocked), \
                patch('transporter.apple.execute', return_value={'status': 'draft'}) as apple:
            result = self.command('release-draft', '--manifest', str(self.path), '--version', '0.1.3',
                                  '--version-code', '17', '--build-number', '8', '--ipa', 'new.ipa')
        self.assertEqual(result['stores'], {'apple': {'status': 'draft'}, 'google': blocked})
        self.assertEqual(apple.call_args.args[0], 'draft')
        self.assertEqual(apple.call_args.args[1]['platforms']['apple'], {
            'bundleId': 'example.orchard.ios', 'version': '0.1.3', 'buildNumber': '8', 'artifact': 'new.ipa',
        })
