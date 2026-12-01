import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from transporter import google
from tests.test_assets import png


class FakePlay:
    def __init__(self):
        self.actor = 'test'
        self.calls = []
        self.edits = 0
        self.listing = {'language': 'en-US', 'title': 'Old', 'video': 'retained'}
        self.images = []
        self.bundles = []
        self.track = {'track': 'production', 'releases': [{'versionCodes': ['1'], 'status': 'completed'}]}
        self.lifecycle = [{'activeArtifacts': [{'versionCode': 1}], 'releaseLifecycleState': 'RELEASE_LIFECYCLE_STATE_PUBLISHED'}]
        self.products = {}
        self.details = {'defaultLanguage': 'en-US'}

    def call(self, method, path, *, body=None, media=None, params=None):
        self.calls.append((method, path, body, params))
        if path == 'tracks/production/releases':
            return {'releases': self.lifecycle}
        if path == 'edits' and method == 'POST':
            self.edits += 1
            return {'id': f'e{self.edits}', 'expiryTimeSeconds': '9999999999'}
        if path == 'edits/e1':
            return {'id': 'e1'}
        if path.endswith(':validate'):
            return {}
        if path.endswith(':commit'):
            self.lifecycle.append({'activeArtifacts': [{'versionCode': 2}], 'releaseLifecycleState': 'RELEASE_LIFECYCLE_STATE_IN_REVIEW'})
            return {'id': 'e1'}
        if path.endswith('/details'):
            if method == 'PATCH':
                self.details.update(body)
            return self.details
        if path.endswith('/listings/en-US'):
            if method in ('PATCH', 'PUT'):
                self.listing.update(body)
            return self.listing
        if path.endswith('/phoneScreenshots'):
            if method == 'GET':
                return {'images': self.images}
            if method == 'DELETE':
                self.images = []
                return {}
            self.images.append({'sha256': hashlib.sha256(media.read_bytes()).hexdigest()})
            return {'image': self.images[-1]}
        if path.endswith('/bundles'):
            if method == 'GET':
                return {'bundles': self.bundles}
            self.bundles.append({'versionCode': 2, 'sha256': hashlib.sha256(media.read_bytes()).hexdigest()})
            return self.bundles[-1]
        if path.endswith('/tracks/production'):
            if method == 'PUT':
                self.track = body
            return self.track
        if path == 'subscriptions/pro' and method == 'GET':
            return self.products.get('pro')
        if path == 'subscriptions:batchUpdate':
            self.products['pro'] = body['requests'][0]['subscription']
            return {'subscriptions': [self.products['pro']]}
        raise AssertionError((method, path))


class GoogleWorkflowTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 's.png').write_bytes(png(320, 640))
        (self.root / 'release.aab').write_bytes(b'bundle')
        self.app = {'packageName': 'com.example.app', 'defaultLocale': 'en-US', 'versionCode': 2,
                    'locales': {'en-US': {'title': 'New', 'shortDescription': 'Short', 'fullDescription': 'Full',
                                         'images': {'phoneScreenshots': ['s.png']}}},
                    'artifact': 'release.aab', 'purchases': []}
        self.manifest = {'product': {}, 'platforms': {'google': self.app}}
        self.api = FakePlay()
        self.client = self.enter_patch(patch.object(google, 'PlayClient', return_value=self.api))
        self.artifact = {'packageName': self.app['packageName'], 'versionCode': 2, 'versionName': '0.1.0',
                         'targetSdk': 35, 'minSdk': 23, 'permissions': []}
        self.inspector = self.enter_patch(patch.object(google, 'inspect_aab', return_value=self.artifact))

    def enter_patch(self, ctx):
        self.addCleanup(ctx.stop)
        return ctx.start()

    def action(self, name):
        return google.execute(name, self.manifest, self.root, {'serviceAccountPath': '/outside/key.json'})

    def test_complete_update_stays_in_same_edit_until_submit(self):
        self.assertEqual(self.action('plan')['status'], 'planned')
        self.client.assert_not_called()
        self.assertEqual(self.action('apply')['status'], 'applied')
        self.assertEqual(self.api.listing['video'], 'retained')
        self.assertEqual(self.action('upload')['status'], 'uploaded')
        self.assertEqual(self.action('verify')['status'], 'verified')
        self.assertEqual(self.action('upload')['status'], 'uploaded')
        self.assertEqual(self.api.edits, 1)
        uploads = [call for call in self.api.calls if call[0] == 'POST' and call[1].endswith('/bundles')]
        self.assertEqual(len(uploads), 1)
        self.assertEqual(self.action('submit')['status'], 'blocked')
        self.assertFalse(any(path.endswith(':commit') for _, path, _, _ in self.api.calls))
        self.app['review'] = {'managedPublishingConfirmed': True, 'pendingChangesChecked': True}
        self.assertEqual(self.action('submit')['status'], 'submitted')
        self.assertEqual(self.action('submit')['status'], 'submitted')
        commits = [call for call in self.api.calls if call[1].endswith(':commit')]
        self.assertEqual(len(commits), 1)
        self.assertEqual(commits[0][3]['changesInReviewBehavior'], 'ERROR_IF_IN_REVIEW')

    def test_submit_retry_keeps_receipt_when_old_publication_is_no_longer_listed(self):
        self.action('apply')
        self.action('upload')
        self.app['review'] = {'managedPublishingConfirmed': True, 'pendingChangesChecked': True}
        self.assertEqual(self.action('submit')['status'], 'submitted')
        self.api.lifecycle.pop(0)
        receipt = self.action('submit')
        self.assertEqual(receipt['status'], 'submitted')
        self.assertEqual(receipt['versionCode'], '2')
        self.assertEqual(receipt['track'], 'production')
        self.assertEqual(sum(call[1].endswith(':commit') for call in self.api.calls), 1)

    def test_existing_wrong_bundle_is_blocked(self):
        self.api.bundles = [{'versionCode': 2, 'sha256': 'different'}]
        self.assertEqual(self.action('upload')['status'], 'blocked')
        self.assertEqual(self.api.track['releases'], [{'versionCodes': ['1'], 'status': 'completed'}])

    def test_product_merges_undeclared_locales_and_prices(self):
        self.app['purchases'] = [{'productId': 'pro', 'type': 'subscription', 'regionsVersion': '2022/02',
                                  'listings': [{'languageCode': 'en-US', 'title': 'New'}]}]
        self.api.products['pro'] = {'productId': 'pro', 'listings': [{'languageCode': 'fr-FR', 'title': 'Ancien'},
                                                                    {'languageCode': 'en-US', 'description': 'Keep'}]}
        self.assertEqual(self.action('apply')['status'], 'applied')
        product = self.api.products['pro']
        self.assertEqual(product['listings'], [{'languageCode': 'fr-FR', 'title': 'Ancien'},
                                               {'languageCode': 'en-US', 'description': 'Keep', 'title': 'New'}])
        self.assertEqual(self.action('apply')['status'], 'applied')
        self.assertEqual(sum(call[1].endswith(':batchUpdate') for call in self.api.calls), 1)

    def test_drift_blocks_review(self):
        self.action('apply')
        self.action('upload')
        self.app['review'] = {'managedPublishingConfirmed': True, 'pendingChangesChecked': True}
        self.api.listing['title'] = 'Changed'
        self.assertEqual(self.action('submit')['status'], 'blocked')
        self.assertFalse(any(path.endswith(':commit') for _, path, _, _ in self.api.calls))

    def test_retry_after_validation_failure_keeps_original_draft_identity(self):
        self.action('apply')
        self.action('upload')
        self.app['review'] = {'managedPublishingConfirmed': True, 'pendingChangesChecked': True}
        call = self.api.call

        def unavailable(method, path, **kwargs):
            if path.endswith(':validate'):
                raise google.PlayError('temporary validation failure')
            return call(method, path, **kwargs)

        with patch.object(self.api, 'call', side_effect=unavailable):
            self.assertEqual(self.action('submit')['status'], 'blocked')
        self.assertEqual(self.action('submit')['status'], 'submitted')

    def test_unrelated_existing_review_is_not_claimed_as_our_submission(self):
        self.app['review'] = {'managedPublishingConfirmed': True, 'pendingChangesChecked': True}
        self.api.lifecycle.append({'activeArtifacts': [{'versionCode': 2}],
                                   'releaseLifecycleState': 'RELEASE_LIFECYCLE_STATE_IN_REVIEW'})
        self.assertEqual(self.action('submit')['status'], 'blocked')

    def test_one_time_product_uses_native_purchase_options_endpoint(self):
        self.app['purchases'] = [{
            'type': 'oneTimeProduct', 'productId': 'extra', 'regionsVersion': '2022/02',
            'listings': [{'languageCode': 'en-US', 'title': 'Extra', 'description': 'Extra capacity'}],
            'purchaseOptions': [{'purchaseOptionId': 'buy', 'buyOption': {},
                                 'regionalPricingAndAvailabilityConfigs': [
                                     {'regionCode': 'US', 'price': {'currencyCode': 'USD', 'units': '2'},
                                      'availability': 'AVAILABLE'}]}],
        }]
        call = self.api.call
        updated = []

        def products(method, path, **kwargs):
            if path == 'oneTimeProducts/extra':
                return updated[-1] if updated else None
            if path == 'oneTimeProducts:batchUpdate':
                request = kwargs['body']['requests'][0]
                self.assertEqual(request['regionsVersion'], {'version': '2022/02'})
                self.assertEqual(request['allowMissing'], True)
                updated.append(request['oneTimeProduct'])
                return {'oneTimeProducts': updated}
            return call(method, path, **kwargs)

        with patch.object(self.api, 'call', side_effect=products):
            self.assertEqual(self.action('apply')['status'], 'applied')
            self.assertEqual(self.action('apply')['status'], 'applied')
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0]['purchaseOptions'][0]['buyOption'], {})

    def test_first_publication_requires_console(self):
        self.api.lifecycle.clear()
        result = self.action('submit')
        self.assertIn('First publication', result['reason'])
        self.assertEqual(result['publication'], {'kind': 'firstProduction', 'submission': 'console'})
        self.assertIn('productionCountries', {check['id'] for check in result['consoleChecks']})
        self.assertEqual(self.api.calls, [('GET', 'tracks/production/releases', None, None)])
        self.assertFalse((self.root / '.vb-transporter').exists())

    def test_production_update_requires_attestations_after_lifecycle_read(self):
        result = self.action('submit')
        self.assertIn('all pending changes', result['reason'])
        self.assertEqual(self.api.calls, [('GET', 'tracks/production/releases', None, None)])
        self.assertFalse((self.root / '.vb-transporter').exists())

    def test_null_optional_fields_preserve_existing_metadata(self):
        self.app['locales']['en-US']['video'] = None
        self.app['contactEmail'] = None
        self.app['locales']['en-US']['releaseNotes'] = None
        self.api.details['contactEmail'] = 'keep@example.invalid'
        self.action('apply')
        self.action('upload')
        self.assertEqual(self.api.listing['video'], 'retained')
        self.assertEqual(self.api.details['contactEmail'], 'keep@example.invalid')
        self.assertNotIn('releaseNotes', self.api.track['releases'][-1])

    def test_local_plan_exposes_missing_identifiers_and_unconfigured_purchases(self):
        self.app['packageName'] = None
        self.app['purchases'] = [{'productId': 'extra', 'type': None}]
        plan = self.action('plan')
        self.assertEqual(plan['status'], 'planned')
        self.assertEqual(plan['productIds'], ['extra'])
        self.assertGreaterEqual(len(plan['gaps']), 2)
        self.client.assert_not_called()

    def test_plan_uses_aab_permissions_for_review_checks(self):
        self.app['versionName'] = '0.1.0'
        self.app['locales']['en-US']['video'] = 'https://youtu.be/store-listing-video'
        self.artifact['permissions'] = ['com.google.android.gms.permission.AD_ID',
                                        'android.permission.FOREGROUND_SERVICE_MEDIA_PLAYBACK']
        plan = self.action('plan')
        self.inspector.assert_called_once_with((self.root / 'release.aab').resolve(), 'com.example.app', '2', '0.1.0')
        self.assertEqual(plan['artifact'], 'release.aab')
        self.assertEqual(plan['artifactInspection'], self.artifact)
        self.assertEqual(plan['publication']['kind'], 'unknown')
        checks = {check['id']: check for check in plan['reviewChecks']}
        self.assertTrue(checks['advertisingId']['evidence']['permissionDeclared'])
        self.assertEqual(checks['foregroundService']['status'], 'missingVideo')
        self.assertEqual(checks['foregroundService']['manifestField'], 'google.review.foregroundServiceVideos.mediaPlayback')
        self.client.assert_not_called()

    def test_service_video_references_are_local_evidence_and_respect_target_sdk(self):
        self.artifact['permissions'] = ['android.permission.FOREGROUND_SERVICE_MEDIA_PLAYBACK']
        self.app['review'] = {'foregroundServiceVideos': {'mediaPlayback': 'https://youtu.be/review-video'}}
        plan = self.action('plan')
        checks = {check['id']: check for check in plan['reviewChecks']}
        self.assertFalse(checks['advertisingId']['evidence']['permissionDeclared'])
        self.assertEqual(checks['foregroundService']['status'], 'unconfirmed')
        self.assertTrue(checks['foregroundService']['evidence']['videoProvided'])
        self.artifact['targetSdk'] = 33
        self.assertEqual([check['id'] for check in self.action('plan')['reviewChecks']], ['advertisingId'])
        self.artifact['targetSdk'] = 32
        self.assertEqual(self.action('plan')['reviewChecks'], [])

    def test_invalid_aab_blocks_plan_and_upload_before_any_store_call(self):
        self.inspector.side_effect = ValueError('package name does not match')
        plan = self.action('plan')
        self.assertEqual(plan['status'], 'blocked')
        self.assertIn('package name does not match', plan['invalidInputs'][0])
        self.assertEqual(self.action('upload')['status'], 'blocked')
        self.client.assert_not_called()
        self.assertFalse((self.root / '.vb-transporter').exists())

    def test_readiness_reads_exact_release_without_creating_or_touching_an_edit(self):
        self.api.lifecycle.extend([
            {'activeArtifacts': [{'versionCode': 3}], 'releaseLifecycleState': 'RELEASE_LIFECYCLE_STATE_PUBLISHED'},
            {'activeArtifacts': [{'versionCode': 2}], 'releaseLifecycleState': 'RELEASE_LIFECYCLE_STATE_IN_REVIEW'},
        ])
        result = self.action('readiness')
        self.assertEqual(result['status'], 'submitted')
        self.assertEqual(result['publication'], {'kind': 'productionUpdate', 'submission': 'attestationsRequired'})
        self.assertEqual(result['packageName'], 'com.example.app')
        self.assertEqual(result['track'], 'production')
        self.assertEqual(result['versionCode'], '2')
        self.assertEqual(result['activeVersionCodes'], ['2'])
        self.assertEqual(result['releaseLifecycleState'], 'RELEASE_LIFECYCLE_STATE_IN_REVIEW')
        self.assertEqual(self.api.calls, [('GET', 'tracks/production/releases', None, None)])
        self.assertFalse((self.root / '.vb-transporter').exists())

    def test_readiness_for_unknown_app_reports_console_bootstrap(self):
        with patch.object(self.api, 'call', return_value=None) as request:
            result = self.action('readiness')
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['publication']['kind'], 'unknown')
        self.assertIn('Console bootstrap upload', result['reason'])
        request.assert_called_once_with('GET', 'tracks/production/releases')

    def test_readiness_can_read_submitted_release_without_a_valid_local_bundle(self):
        self.api.lifecycle.append({'activeArtifacts': [{'versionCode': 2}],
                                   'releaseLifecycleState': 'RELEASE_LIFECYCLE_STATE_IN_REVIEW'})
        self.inspector.side_effect = ValueError('JDK jarsigner is unavailable')
        result = self.action('readiness')
        self.assertEqual(result['status'], 'submitted')
        self.assertIsNone(result['artifactInspection'])
        self.assertIn('jarsigner', result['invalidInputs'][0])
        self.assertEqual(result['reviewChecks'][0]['status'], 'invalid')
        self.assertEqual(self.api.calls, [('GET', 'tracks/production/releases', None, None)])

    def test_verify_reports_store_hashes_version_and_track(self):
        self.action('apply')
        uploaded = self.action('upload')
        result = self.action('verify')
        self.assertEqual(result['checked']['images']['en-US/phoneScreenshots'], [hashlib.sha256((self.root / 's.png').read_bytes()).hexdigest()])
        self.assertEqual(result['checked']['bundle'], {'versionCode': '2', 'sha256': uploaded['sha256']})
        self.assertEqual(result['checked']['trackRelease']['status'], 'draft')

    def test_invalid_graphic_blocks_apply_before_any_call(self):
        (self.root / 's.png').write_bytes(b'not an image')
        self.assertEqual(self.action('apply')['status'], 'blocked')
        self.client.assert_not_called()
