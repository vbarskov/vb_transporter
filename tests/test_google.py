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
        self.assertEqual(self.action('submit')['status'], 'blocked')
        self.assertFalse(any(path.endswith(':commit') for _, path, _, _ in self.api.calls))
        self.app['review'] = {'managedPublishingConfirmed': True, 'pendingChangesChecked': True}
        self.assertEqual(self.action('submit')['status'], 'submitted')
        self.assertEqual(self.action('submit')['status'], 'submitted')
        commits = [call for call in self.api.calls if call[1].endswith(':commit')]
        self.assertEqual(len(commits), 1)
        self.assertEqual(commits[0][3]['changesInReviewBehavior'], 'ERROR_IF_IN_REVIEW')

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
        self.app['review'] = {'managedPublishingConfirmed': True, 'pendingChangesChecked': True}
        self.api.lifecycle.clear()
        self.assertIn('First publication', self.action('submit')['reason'])
        self.assertFalse(any(path.endswith(':commit') for _, path, _, _ in self.api.calls))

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
