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
