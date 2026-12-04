import copy
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from transporter import google, google_api


REVIEW_MESSAGE = ('Changes are sent for review automatically. '
                  'The query parameter changesNotSentForReview must not be set.')


class PlayDraftAPI:
    def __init__(self):
        self.actor = 'test'
        self.calls = []
        self.open_edits = {}
        self.edits = 0
        self.store = dict(track='production', releases=[{
            'name': '0.1.2', 'versionCodes': ['1'], 'status': 'completed',
            'releaseNotes': [{'language': 'en-US', 'text': 'Current stable'}],
        }])
        self.bundles = []
        self.requires_review = False
        self.commit_error = None
        self.lose_commit_response = False
        self.changed_on_commit = False

    def call(self, method, path, *, body=None, media=None, params=None):
        self.calls.append((method, path, copy.deepcopy(body), params))
        if path == 'edits' and method == 'POST':
            self.open_edits.clear()
            self.edits += 1
            name = f'e{self.edits}'
            self.open_edits[name] = (copy.deepcopy(self.store), copy.deepcopy(self.bundles))
            return {'id': name, 'expiryTimeSeconds': '9999999999'}
        if path == 'tracks/production/releases':
            raise google.PlayError('Listing releases quota exceeded.')
        eid, _, subresource = path.removeprefix('edits/').partition('/')
        if eid.endswith(':validate'):
            assert eid.removesuffix(':validate') in self.open_edits
            return {}
        if eid.endswith(':commit'):
            if self.commit_error:
                raise self.commit_error
            if self.requires_review and params.get('changesNotSentForReview') == 'true':
                raise google.PlayError('Google Play HTTP 400', status_code=400, api_message=REVIEW_MESSAGE)
            eid = eid.removesuffix(':commit')
            self.store, self.bundles = self.open_edits.pop(eid)
            self.store['releases'].reverse()
            for release in self.store['releases']:
                release.get('releaseNotes', []).reverse()
            if self.changed_on_commit:
                self.store['releases'][0]['releaseNotes'][0]['text'] = 'Changed by Play'
            if self.lose_commit_response:
                raise google.PlayError('Google Play authentication or transport failed.')
            return {'id': eid}
        if not subresource:
            if method == 'DELETE':
                self.open_edits.pop(eid)
                return {}
            return {'id': eid} if eid in self.open_edits else None
        track, bundles = self.open_edits[eid]
        if subresource == 'tracks/production':
            if method == 'PUT':
                self.open_edits[eid] = (copy.deepcopy(body), bundles)
                return copy.deepcopy(body)
            return copy.deepcopy(track)
        if subresource == 'bundles':
            if method == 'POST':
                assert media.suffix == '.aab'
                bundle = {'versionCode': 2, 'sha256': hashlib.sha256(media.read_bytes()).hexdigest()}
                bundles.append(bundle)
                return bundle
            return {'bundles': copy.deepcopy(bundles)}
        raise AssertionError((method, path))


class GoogleSavedDraftTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'release.aab').write_bytes(b'signed bundle fixture')
        self.app = {'packageName': 'com.example.app', 'versionCode': 2, 'versionName': '0.1.3',
                    'releaseName': '0.1.3', 'artifact': 'release.aab',
                    'locales': {'en-US': {'releaseNotes': 'New version', 'images': {'icon': ['not-used.png']}},
                                'ru-RU': {'releaseNotes': 'Новая версия'}}}
        self.api = PlayDraftAPI()
        for name, result in [('PlayClient', self.api), ('inspect_aab', {'versionName': '0.1.3'})]:
            target = patch.object(google, name, return_value=result)
            target.start()
            self.addCleanup(target.stop)

    def draft(self, **kwargs):
        return google.draft(self.app, self.root, {}, **kwargs)

    def commits(self):
        return [params for method, path, _, params in self.api.calls if path.endswith(':commit')]

    def uploads(self):
        return [path for method, path, _, _ in self.api.calls if method == 'POST' and path.endswith('/bundles')]

    def test_saves_and_verifies_draft_without_changing_live_release(self):
        active, = copy.deepcopy(self.api.store['releases'])
        result = self.draft()
        self.assertEqual(result['status'], 'draft')
        self.assertEqual(result['scope'], 'saved Play release')
        self.assertTrue(result['committed'])
        self.assertTrue(result['verified'])
        self.assertEqual(result['trackReleaseStatus'], 'draft')
        self.assertEqual(self.api.store['releases'][-1], active)
        self.assertEqual(self.api.store['releases'][0]['versionCodes'], ['2'])
        self.assertEqual(self.api.edits, 2)
        self.assertEqual(self.commits(), [{'changesNotSentForReview': 'true',
                                           'changesInReviewBehavior': 'ERROR_IF_IN_REVIEW'}])
        self.assertEqual(len(self.uploads()), 1)
        self.assertEqual(self.draft()['status'], 'draft')
        self.assertEqual(len(self.commits()), 1)
        self.assertEqual(len(self.uploads()), 1)

    def test_review_approval_resumes_the_same_staged_artifact(self):
        self.api.requires_review = True
        result = self.draft()
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['scope'], 'uncommitted Play edit')
        self.assertTrue(result['requiresAutomaticReviewApproval'])
        self.assertEqual(result['edit']['id'], 'e1')
        self.assertEqual(result['edit']['expiryTimeSeconds'], '9999999999')
        self.assertEqual(len(self.api.store['releases']), 1)
        self.assertEqual(self.draft(allow_automatic_review=True)['status'], 'draft')
        self.assertEqual(len(self.uploads()), 1)
        self.assertEqual(self.commits()[-1], {'changesInReviewBehavior': 'ERROR_IF_IN_REVIEW'})

    def test_unrelated_commit_error_does_not_trigger_automatic_review(self):
        self.api.commit_error = google.PlayError('Other error', status_code=400, api_message='Other')
        result = self.draft(allow_automatic_review=True)
        self.assertEqual(result['status'], 'blocked')
        self.assertFalse(result.get('requiresAutomaticReviewApproval', False))
        self.assertEqual(len(self.commits()), 1)

    def test_existing_named_notes_only_draft_reuses_metadata(self):
        self.api.store['releases'].append({'name': '0.1.3', 'status': 'draft',
                                           'releaseNotes': [{'language': 'fr-FR', 'text': 'Conserver'}]})
        self.assertEqual(self.draft()['status'], 'draft')
        self.assertEqual(len(self.api.store['releases']), 2)
        draft = next(r for r in self.api.store['releases'] if r['status'] == 'draft')
        self.assertIn({'language': 'fr-FR', 'text': 'Conserver'}, draft['releaseNotes'])

    def test_another_draft_is_preserved(self):
        self.api.store['releases'].append({'name': '0.1.4', 'status': 'draft', 'versionCodes': ['3']})
        self.assertEqual(self.draft()['status'], 'blocked')
        self.assertFalse(self.uploads())
        self.assertFalse(self.commits())

    def test_invalid_notes_fail_before_opening_an_edit_or_uploading(self):
        for text in (7, '📖' * 501):
            with self.subTest(text_type=type(text).__name__):
                self.app['locales']['ru-RU']['releaseNotes'] = text
                result = self.draft()
                self.assertEqual(result['status'], 'blocked')
                self.assertIn('ru-RU', result['reason'])
                self.assertIn('500', result['reason'])
                self.assertFalse(self.api.calls)

    def test_existing_listing_edit_is_neither_replaced_nor_committed(self):
        existing = self.api.call('POST', 'edits', body={})
        with google.state_file(self.root, self.app['packageName']) as (pointer, _):
            google.save(pointer, dict(existing, actor=self.api.actor, intent='existing-listing'))
        self.assertEqual(self.draft(allow_automatic_review=True)['status'], 'blocked')
        self.assertEqual(self.api.edits, 1)
        self.assertFalse(self.uploads())
        self.assertFalse(self.commits())

    def test_listing_apply_cannot_discard_an_open_release_draft(self):
        self.api.requires_review = True
        self.assertTrue(self.draft()['requiresAutomaticReviewApproval'])
        manifest = {'platforms': {'google': {'packageName': self.app['packageName']}}}
        result = google.execute('apply', manifest, self.root, {})
        self.assertIn('open release-only Play edit', result['reason'])
        self.assertEqual(self.api.edits, 1)

    def test_lost_commit_response_is_verified_on_retry_without_reupload(self):
        self.api.lose_commit_response = True
        first = self.draft()
        self.assertEqual(first['status'], 'partial')
        self.assertEqual(first['scope'], 'unconfirmed Play commit')
        self.assertEqual(self.draft()['status'], 'draft')
        self.assertEqual(len(self.commits()), 1)
        self.assertEqual(len(self.uploads()), 1)

    def test_committed_but_changed_readback_is_reported_as_unverified(self):
        self.api.changed_on_commit = True
        result = self.draft()
        self.assertEqual(result['status'], 'partial')
        self.assertTrue(result['committed'])
        self.assertFalse(result['verified'])

    def test_aab_uses_play_media_type_not_system_mime_table(self):
        with patch.object(google_api.mimetypes, 'guess_type', return_value=('application/x-authorware-bin', None)):
            self.assertEqual(google_api.upload_content_type(Path('SPEEKA.AAB')), 'application/octet-stream')
