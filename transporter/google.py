"""Google Play metadata, monetization, release preparation and review."""
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import google_products
from .android_artifact import inspect_aab
from .assets import validate_asset
from .google_api import PlayClient, PlayError

TEXT = ('title', 'shortDescription', 'fullDescription', 'video')
SINGLE_IMAGES = {'icon', 'featureGraphic', 'tvBanner'}
IMAGES = SINGLE_IMAGES | {'phoneScreenshots', 'sevenInchScreenshots', 'tenInchScreenshots',
                          'wearScreenshots', 'tvScreenshots'}
MANUAL = [
    'Complete the initial Play Console app record, signing/bootstrap upload and publishing prerequisites.',
    'Review app access, privacy policy, Data safety, ads, content rating, target audience, category, countries, pricing and account declarations in Play Console.',
    'Review purchase/base-plan activation, optional offers and existing subscriber price migrations separately.',
]
LIFECYCLE = 'RELEASE_LIFECYCLE_STATE_'
AD_ID = 'com.google.android.gms.permission.AD_ID'
FOREGROUND_SERVICE = 'android.permission.FOREGROUND_SERVICE_'
CONSOLE = 'https://play.google.com/console/'
PLAY_HELP = 'https://support.google.com/googleplay/android-developer/answer/'
AUTOMATIC_REVIEW_REQUIRED = ('Changes are sent for review automatically. '
                             'The query parameter changesNotSentForReview must not be set.')


def local_file(root, value):
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        raise PlayError('Provide a file path relative to the manifest directory.')
    path = (root / value).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise PlayError(f'Missing or out-of-scope local file: {value}.')
    return path


def digest(path):
    hasher = hashlib.sha256()
    with path.open('rb') as data:
        for chunk in iter(lambda: data.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def text_fields(record, keys):
    return {k: record[k] for k in keys if record.get(k) is not None}


def details(app):
    result = text_fields(app, ('contactEmail', 'contactPhone', 'contactWebsite'))
    if app.get('defaultLocale'):
        result['defaultLanguage'] = app['defaultLocale']
    return result


def inventory(app, root):
    locales = app.get('locales') or {}
    images = {}
    for language, listing in locales.items():
        for kind, names in listing.get('images', {}).items():
            if kind not in IMAGES or not isinstance(names, list) or not names:
                raise PlayError('Declare a supported Google Play image type with a nonempty, ordered file list.')
            if kind in SINGLE_IMAGES and len(names) != 1:
                raise PlayError(f'{language}/{kind} requires exactly one image.')
            paths = [local_file(root, name) for name in names]
            for path in paths:
                errors = validate_asset(path, 'google', kind)
                if errors:
                    raise PlayError(f'{language}/{kind}/{path.name}: {", ".join(errors)}')
            images[(language, kind)] = [(path, digest(path)) for path in paths]
    return images


def intent(app, images):
    # If declarations were removed or changed, a fresh edit keeps stale draft data out of the submission.
    owned = {'details': details(app), 'locales': app.get('locales'), 'versionCode': app.get('versionCode'),
             'track': app.get('track', 'production'), 'releaseName': app.get('releaseName'),
             'releaseNotes': app.get('releaseNotes'), 'purchases': app.get('purchases'),
             'images': {'/'.join(k): [h for _, h in v] for k, v in images.items()}}
    return hashlib.sha256(json.dumps(owned, sort_keys=True).encode()).hexdigest()


@contextmanager
def state_file(root, package):
    directory = root / '.vb-transporter'
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink():
        raise PlayError('Use a local .vb-transporter directory for the Play edit pointer.')
    pointer = directory / f'google-{package}.json'
    with pointer.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if pointer.exists():
            try:
                state = json.loads(pointer.read_text())
            except ValueError:
                raise PlayError('The saved Play edit pointer is unreadable. Check the staging directory.') from None
        else:
            state = {}
        yield pointer, state


def save(pointer, state):
    with tempfile.NamedTemporaryFile(mode='w', dir=pointer.parent, delete=False) as data:
        json.dump(state, data)
    os.replace(data.name, pointer)


def edit_for(api, action, pointer, state, fingerprint):
    current = state.get('id')
    if current and state.get('actor') != api.actor:
        raise PlayError('The staged edit belongs to another service account. Use its credentials or a separate release workspace.')
    expires = state.get('expiryTimeSeconds')
    if current and state.get('draftBundle'):
        if (not expires or int(expires) > time.time()) and api.call('GET', 'edits/' + quote(current, safe='')) is not None:
            raise PlayError('Use draft to finish the open release-only Play edit before starting another operation.')
        current = None
    if current and state.get('intent') != fingerprint:
        if action not in ('apply', 'upload'):
            raise PlayError('The manifest or local assets changed. Stage the current manifest with apply and upload.')
        current = None
    if current and (not expires or int(expires) > time.time()) and api.call('GET', 'edits/' + quote(current, safe='')) is not None:
        return current, False
    if action == 'submit':
        raise PlayError('The staged edit expired or is missing. Run apply and upload to stage the package again.')
    response = api.call('POST', 'edits', body={})
    eid = response['id']
    if action != 'verify':
        state.clear()
        state.update(id=eid, actor=api.actor, intent=fingerprint, expiryTimeSeconds=response.get('expiryTimeSeconds'))
        save(pointer, state)
    return eid, action == 'verify'


def listing_diff(api, app, base, images, write, checked):
    diff = []
    # Create any new localization before it is selected as the default language.
    for lang, listing in app.get('locales', {}).items():
        path = f'{base}/listings/{quote(lang, safe="")}'
        wanted = text_fields(listing, TEXT)
        if not wanted:
            continue
        remote = api.call('GET', path)
        checked['listingFields'][lang] = [k for k in wanted if remote is not None and k in remote]
        changed = {key: value for key, value in wanted.items() if (remote or {}).get(key) != value}
        if changed:
            diff.append(f'{lang} ({", ".join(changed)})')
            if write:
                api.call('PATCH' if remote is not None else 'PUT', path, body=dict(changed, language=lang))
    wanted = details(app)
    if wanted:
        remote = api.call('GET', base + '/details') or {}
        checked['detailFields'] = [k for k in wanted if k in remote]
        changes = {k: v for k, v in wanted.items() if remote.get(k) != v}
        if changes:
            diff.append('details (' + ', '.join(changes) + ')')
            if write:
                api.call('PATCH', base + '/details', body=changes)
    for (lang, kind), files in images.items():
        path = f'{base}/listings/{quote(lang, safe="")}/{kind}'
        remote = api.call('GET', path) or {}
        old_hashes = [i.get('sha256', '').lower() for i in remote.get('images', [])]
        checked['images'][f'{lang}/{kind}'] = old_hashes
        if [h for _, h in files] == old_hashes:
            continue
        diff.append(f'{lang}/{kind}')
        if write:
            if old_hashes:
                api.call('DELETE', path)
            for file, _ in files:
                api.call('POST', path, media=file)
    return diff


def version_code(app):
    value = app.get('versionCode')
    if isinstance(value, bool) or not re.fullmatch(r'[1-9][0-9]*', str(value)):
        raise PlayError('Provide the positive integer versionCode of the signed AAB.')
    return str(value)


def inspect_artifact(app, root):
    file = local_file(root, app.get('artifact'))
    if file.suffix.lower() != '.aab':
        raise PlayError('Provide a signed .aab as the Google Play artifact.')
    code = version_code(app)
    try:
        return file, inspect_aab(file, app['packageName'], code, app.get('versionName'))
    except (OSError, ValueError) as error:
        raise PlayError(f'AAB inspection failed: {error}') from None


def https_url(value):
    if not isinstance(value, str) or re.search(r'\s', value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme == 'https' and bool(url.hostname) and url.username is None
    except ValueError:
        return False


def review_checks(app, artifact):
    if not artifact:
        return []
    target = artifact.get('targetSdk')
    if target is None:
        return [{'id': 'targetSdk', 'status': 'unconfirmed',
                 'action': 'Check the target SDK in the AAB manifest to determine applicable App content declarations.'}]
    permissions = set(artifact.get('permissions', []))
    checks = []
    if target >= 33:
        checks.append({
            'id': 'advertisingId', 'status': 'unconfirmed',
            'evidence': {'targetSdk': target, 'permissionDeclared': AD_ID in permissions},
            'consolePath': 'Policy and programs > App content > Advertising ID',
            'action': 'Complete the Advertising ID declaration. Check whether the app or any SDK uses the ID.',
            'helpUrl': PLAY_HELP + '6048248',
        })
    if target >= 34:
        videos = (app.get('review') or {}).get('foregroundServiceVideos') or {}
        if not isinstance(videos, dict):
            raise PlayError('Provide foregroundServiceVideos as a map from service types to review video URLs.')
        for permission in sorted(permissions):
            if not permission.startswith(FOREGROUND_SERVICE):
                continue
            first, *rest = permission.removeprefix(FOREGROUND_SERVICE).lower().split('_')
            service = first + ''.join(part.title() for part in rest)
            has_video = https_url(videos.get(service))
            checks.append({
                'id': 'foregroundService', 'status': 'unconfirmed' if has_video else 'missingVideo',
                'evidence': {'targetSdk': target, 'permission': permission, 'serviceType': service,
                             'videoProvided': has_video},
                'consolePath': 'Policy and programs > App content > Foreground service permissions',
                'action': ('Describe the user-facing use of this service and provide a review video showing how to '
                           'start the feature and how it works. Confirm the declaration in Play Console.'),
                'manifestField': f'google.review.foregroundServiceVideos.{service}',
                'helpUrl': PLAY_HELP + '13392821',
            })
    alignment = artifact.get('alignment') or {}
    if target >= 35 and alignment.get('status') in ('incompatible', 'unconfirmed'):
        checks.append({
            'id': 'nativePageSize', 'status': alignment['status'],
            'action': 'Check 16 KB page-size support for the native libraries and the APKs generated from this AAB.',
            'helpUrl': 'https://developer.android.com/guide/practices/page-sizes',
        })
    return checks


def publication_checks(app, rows=None):
    track = app.get('track', 'production')
    checks = [
        {'id': 'appContent', 'consolePath': 'Policy and programs > App content',
         'action': 'Complete applicable app access, privacy policy, Data safety, ads, content rating and target audience declarations.'},
    ]
    if track != 'production':
        return {'kind': 'testingTrack', 'submission': 'console'}, checks
    if rows is None or not any(row.get('releaseLifecycleState') == LIFECYCLE + 'PUBLISHED' for row in rows):
        checks.extend([
            {'id': 'productionAccess', 'consolePath': 'Dashboard > Production',
             'action': 'Check Production access and complete any testing or account verification Play Console requires.'},
            {'id': 'productionCountries', 'consolePath': 'Release > Production > Countries / regions',
             'action': 'Select the countries and regions where the app should be available.'},
            {'id': 'appPricing', 'consolePath': 'Monetize with Play > App pricing',
             'action': 'Confirm the app is configured as free or paid and check applicable prices.'},
            {'id': 'appSigningAndRelease', 'consolePath': 'Release > Production > Releases',
             'action': 'Confirm Play App Signing and create or verify the production release with the intended AAB.'},
            {'id': 'firstProductionReview', 'consolePath': 'Publishing overview',
             'action': 'Check the changes and send the first production release for review from Play Console.',
             'helpUrl': PLAY_HELP + '9859654'},
        ])
        if rows is None:
            return {'kind': 'unknown', 'submission': 'undetermined'}, checks
        return {'kind': 'firstProduction', 'submission': 'console'}, checks
    review = app.get('review') or {}
    if review.get('managedPublishingConfirmed') is not True or review.get('pendingChangesChecked') is not True:
        checks.append({'id': 'managedPublishing', 'consolePath': 'Publishing overview',
                       'action': 'Confirm managed publishing is on and verify that all pending changes belong to this submission.',
                       'manifestFields': ['google.review.managedPublishingConfirmed', 'google.review.pendingChangesChecked']})
        return {'kind': 'productionUpdate', 'submission': 'attestationsRequired'}, checks
    return {'kind': 'productionUpdate', 'submission': 'managedPublishing'}, checks


def find_bundle(api, base, code):
    response = api.call('GET', base + '/bundles') or {}
    return next((b for b in response.get('bundles', []) if str(b['versionCode']) == code), None)


def release_notes(app):
    configured = app.get('releaseNotes')
    if configured is not None and not isinstance(configured, dict):
        raise PlayError('Provide Google Play releaseNotes as a map from locales to text.')
    notes = dict(configured or {})
    locales = app.get('locales')
    if locales is not None and not isinstance(locales, dict):
        raise PlayError('Provide Google Play locales as a map from locale names to records.')
    for lang, listing in (locales or {}).items():
        if not isinstance(listing, dict):
            raise PlayError(f'{lang}: provide a locale record for Google Play release notes.')
        if listing.get('releaseNotes') is not None:
            notes[lang] = listing['releaseNotes']
    for lang, value in notes.items():
        if not isinstance(lang, str) or not lang.strip():
            raise PlayError('Provide a nonempty locale name for each Google Play release note.')
        if value is not None and (not isinstance(value, str) or len(value) > 500):
            raise PlayError(f'{lang}: Google Play release notes must be text with at most 500 characters.')
    return [{'language': lang, 'text': value} for lang, value in sorted(notes.items()) if value is not None]


def release_spec(app):
    new = {'versionCodes': [version_code(app)], 'status': 'draft'}
    if app.get('releaseName'):
        new['name'] = app['releaseName']
    notes = release_notes(app)
    if notes:
        new['releaseNotes'] = notes
    return new


def stage_release(api, app, base, file, expected, wanted):
    code = wanted['versionCodes'][0]
    track_path = base + '/tracks/' + quote(app.get('track', 'production'), safe='')
    track = api.call('GET', track_path)
    if track is None:
        raise PlayError('Create the requested track in Play Console before staging.')
    releases = track.get('releases', [])
    match = None
    for existing in releases:
        codes = [str(c) for c in existing.get('versionCodes', [])]
        notes_only = not codes and wanted.get('name') and existing.get('name') == wanted['name']
        if code in codes or notes_only:
            if existing['status'] != 'draft' or codes not in ([], [code]) or match is not None:
                raise PlayError('The versionCode already belongs to another release configuration.')
            match = existing
        elif existing.get('status') == 'draft':
            raise PlayError('The track contains another draft. Resolve it in Play Console before staging.')
    remote = find_bundle(api, base, code)
    uploaded = remote is None
    if uploaded:
        remote = api.call('POST', base + '/bundles', media=file)
    if str(remote.get('versionCode')) != code or remote.get('sha256', '').lower() != expected:
        raise PlayError('Uploaded bundle versionCode or SHA-256 differs from the manifest and local artifact.')
    desired = dict(match or {})
    if 'releaseNotes' in wanted and match:
        old_notes = {n['language']: n for n in match.get('releaseNotes', [])}
        old_notes.update({n['language']: n for n in wanted['releaseNotes']})
        wanted['releaseNotes'] = list(old_notes.values())
    desired.update(wanted)
    planned = track
    if desired != match:
        planned = dict(track, releases=[r for r in releases if r is not match] + [desired])
        api.call('PUT', track_path, body=planned)
    result = {'status': 'uploaded', 'scope': 'uncommitted Play edit', 'versionCode': code, 'sha256': expected,
              'packageName': app['packageName'], 'track': track['track'], 'trackReleaseStatus': 'draft'}
    return result, planned, uploaded or desired != match


def track_snapshot(track):
    records = []
    for release in track.get('releases', []):
        normal = dict(release, versionCodes=sorted(str(c) for c in release.get('versionCodes', [])),
                      releaseNotes=sorted(release.get('releaseNotes', []), key=lambda note: note['language']))
        country_targeting = release.get('countryTargeting')
        if country_targeting:
            normal['countryTargeting'] = dict(country_targeting, countries=sorted(country_targeting.get('countries', [])))
        records.append(json.dumps(normal, sort_keys=True))
    return dict(track, releases=sorted(records))


def verify_draft_snapshot(api, base, result, planned):
    track = api.call('GET', base + '/tracks/' + quote(result['track'], safe=''))
    if track is None or track_snapshot(track) != track_snapshot(planned):
        raise PlayError('The Play track did not match the requested draft, release notes and existing releases.')
    remote = find_bundle(api, base, result['versionCode']) or {}
    if remote.get('sha256', '').lower() != result['sha256']:
        raise PlayError('The Play draft bundle does not match the requested SHA-256.')


def open_draft_edit(api, pointer, state, bundle):
    eid = state.get('id')
    expires = state.get('expiryTimeSeconds')
    if eid and (not expires or int(expires) > time.time()):
        if state.get('actor') != api.actor:
            raise PlayError('The staged edit belongs to another service account. Use its credentials or a separate release workspace.')
        if api.call('GET', 'edits/' + quote(eid, safe='')) is not None:
            if state.get('draftBundle') != bundle:
                raise PlayError('The open Play edit belongs to a different operation or build. Finish it before saving this release draft.')
            return eid, False
    opened = api.call('POST', 'edits', body={})
    state.clear()
    state.update(id=opened['id'], actor=api.actor, draftBundle=bundle, expiryTimeSeconds=opened.get('expiryTimeSeconds'))
    save(pointer, state)
    return opened['id'], True


def commit_draft(api, base, allow_automatic_review):
    params = {'changesInReviewBehavior': 'ERROR_IF_IN_REVIEW'}
    try:
        api.call('POST', base + ':commit', params=dict(params, changesNotSentForReview='true'))
    except PlayError as error:
        if error.status_code != 400 or error.api_message != AUTOMATIC_REVIEW_REQUIRED:
            raise
        if not allow_automatic_review:
            return False
        api.call('POST', base + ':commit', params=params)
    return True


def read_committed_draft(api, result, planned):
    fresh_id = api.call('POST', 'edits', body={})['id']
    base = 'edits/' + quote(fresh_id, safe='')
    try:
        verify_draft_snapshot(api, base, result, planned)
    finally:
        api.call('DELETE', base)


def draft(app, root, credentials, *, allow_automatic_review=False):
    package = app.get('packageName')
    track = app.get('track', 'production')
    result = {'status': 'blocked', 'packageName': package, 'track': track, 'consoleUrl': CONSOLE,
              'consolePath': 'Production > Releases' if track == 'production' else 'Testing > Releases'}
    try:
        if not valid_package_name(package):
            raise PlayError('Provide a valid Google Play packageName.')
        file, inspection = inspect_artifact(app, root)
        code = version_code(app)
        if not app.get('releaseName'):
            app = dict(app, releaseName=inspection.get('versionName') or code)
        result.update(version=inspection.get('versionName'), releaseName=app['releaseName'])
        wanted = release_spec(app)
        bundle = {'track': track, 'versionCode': code, 'sha256': digest(file)}
        api = PlayClient(credentials, package)
        with state_file(root, package) as (pointer, state):
            eid, fresh = open_draft_edit(api, pointer, state, bundle)
            base = 'edits/' + quote(eid, safe='')
            result.update(bundle, scope='uncommitted Play edit',
                          edit={'id': eid, 'expiryTimeSeconds': state.get('expiryTimeSeconds')})
            staged, planned, changed = stage_release(api, app, base, file, bundle['sha256'], wanted)
            result.update(staged, status='blocked')
            verify_draft_snapshot(api, base, result, planned)
            if fresh and not changed:
                pointer.unlink(missing_ok=True)
                api.call('DELETE', base)
            else:
                api.call('POST', base + ':validate')
                try:
                    committed = commit_draft(api, base, allow_automatic_review)
                except PlayError as error:
                    if error.status_code is None or error.status_code >= 500:
                        result.update(status='partial', scope='unconfirmed Play commit', verified=False)
                    raise
                if not committed:
                    return dict(result, requiresAutomaticReviewApproval=True, reason=(
                        'Google Play requires a commit that may send app changes for review. Approval is required to save this draft.'))
                result.update(committed=True, verified=False, status='partial', scope='saved Play release')
                result.pop('edit')
                pointer.unlink(missing_ok=True)
                read_committed_draft(api, result, planned)
        result.pop('edit', None)
        return dict(result, status='draft', scope='saved Play release', committed=True, verified=True,
                    artifactInspection=inspection)
    except PlayError as error:
        return dict(result, reason=str(error))


def summaries(api, track, *, allow_missing=False):
    response = api.call('GET', 'tracks/' + quote(track, safe='') + '/releases')
    if response is None:
        if allow_missing:
            return None
        raise PlayError('Play app or track is unavailable. Check the package, service-account permissions and Console bootstrap upload.')
    return response.get('releases', [])


def matching_release(rows, code):
    for row in rows:
        if any(str(a.get('versionCode')) == code for a in row.get('activeArtifacts', [])):
            return row
    return None


def lifecycle(rows, code):
    return (matching_release(rows, code) or {}).get('releaseLifecycleState')


def receipt(state):
    statuses = {'IN_REVIEW': 'submitted', 'APPROVED_NOT_PUBLISHED': 'approved', 'PUBLISHED': 'published',
                'NOT_APPROVED': 'blocked', 'NOT_SENT_FOR_REVIEW': 'partial'}
    value = (state or '').removeprefix(LIFECYCLE)
    return {'status': statuses.get(value, 'partial'), 'releaseLifecycleState': state,
            'scope': 'Play release lifecycle',
            'next': 'Inspect Publishing overview for review and publication status.'}


def verify_release(api, app, base, root, checked):
    if not app.get('artifact'):
        return []
    code = version_code(app)
    bundle = find_bundle(api, base, code)
    checked['bundle'] = {'versionCode': code, 'sha256': bundle.get('sha256')} if bundle else None
    if not bundle or bundle.get('sha256', '').lower() != digest(local_file(root, app['artifact'])):
        return ['bundle/versionCode or SHA-256']
    track = api.call('GET', base + '/tracks/' + quote(app.get('track', 'production'), safe='')) or {}
    wanted = release_spec(app)
    for release in track.get('releases', []):
        if code not in release.get('versionCodes', []):
            continue
        checked['trackRelease'] = {'track': track.get('track'), 'versionCodes': release.get('versionCodes'),
                                   'status': release.get('status')}
        if 'name' in wanted and wanted['name'] != release.get('name'):
            return ['track/releaseName']
        if any(n not in release.get('releaseNotes', []) for n in wanted.get('releaseNotes', [])):
            return ['track/releaseNotes']
        return []
    return ['track/versionCode']


def promote(api, app, base, pointer, state, artifact_sha):
    track = api.call('GET', base + '/tracks/production')
    releases = track.get('releases', []) if track else []
    code = version_code(app)
    prepared = state.get('preparedRelease')
    if prepared and state.get('artifactSha256') == artifact_sha and releases == [prepared]:
        return
    target = next((r for r in releases if r.get('versionCodes') == [code] and r.get('status') == 'draft'), None)
    older = [r for r in releases if r is not target]
    if (not target or len(older) != 1 or older[0].get('status') != 'completed'
            or len(older[0].get('versionCodes', [])) != 1 or int(older[0]['versionCodes'][0]) >= int(code)):
        raise PlayError('Automatic review needs one new draft and one older completed production release. Review this track manually.')
    desired = dict(target, status='completed')
    # Persist the identity before the network call, including for a lost response.
    state.update(preparedRelease=desired, artifactSha256=artifact_sha)
    save(pointer, state)
    body = {'track': 'production', 'releases': [desired]}
    api.call('PUT', base + '/tracks/production', body=body)


def submit_guard(app):
    review = app.get('review') or {}
    if review.get('managedPublishingConfirmed') is not True or review.get('pendingChangesChecked') is not True:
        raise PlayError('In Publishing overview, confirm managed publishing is ON and all pending changes belong to this submission. Record both attestations in google.review.')
    if not app.get('artifact'):
        raise PlayError('Provide the signed AAB and stage it using upload before submit.')
    version_code(app)


def readiness(api, app, artifact, artifact_error):
    track = app.get('track', 'production')
    code = version_code(app) if app.get('versionCode') is not None else None
    checks = review_checks(app, artifact)
    if artifact_error:
        checks.append({'id': 'artifact', 'status': 'invalid', 'reason': artifact_error,
                       'action': 'Check the signed AAB and rerun plan to validate the local artifact.'})
    elif not artifact:
        checks.append({'id': 'artifact', 'status': 'missing',
                       'action': 'Configure the signed AAB in google.artifact to check the local package and permissions.'})
    rows = summaries(api, track, allow_missing=True)
    release = matching_release(rows or [], code)
    current = release.get('releaseLifecycleState') if release else None
    publication, console_checks = publication_checks(app, rows)
    active_codes = [str(a['versionCode']) for a in (release or {}).get('activeArtifacts', [])
                    if a.get('versionCode') is not None]
    result = dict(receipt(current), packageName=app['packageName'], track=track, versionCode=code,
                  scope='read-only Google Play release lifecycle', publication=publication,
                  activeVersionCodes=active_codes, artifact=app.get('artifact'), artifactInspection=artifact,
                  reviewChecks=checks, consoleUrl=CONSOLE, consoleChecks=console_checks)
    if artifact_error:
        result['invalidInputs'] = [artifact_error]
    if rows is None:
        result.update(status='blocked',
                      reason='Play app or track is unavailable. Check the package, service-account permissions and Console bootstrap upload.')
    return result


def do_online(action, app, root, api, images, artifact_file=None):
    track = app.get('track', 'production')
    package = app['packageName']
    if action == 'connect':
        summaries(api, track)
        return {'status': 'connected', 'packageName': package, 'track': track, 'scope': 'read access to the specified Play track'}
    code = str(app.get('versionCode', ''))
    identity = {'packageName': package, 'track': track, 'versionCode': code}
    first_release = None
    if action == 'submit':
        if track != 'production':
            raise PlayError('Automated review with a manual publication hold is supported on the production track.')
        rows = summaries(api, track)
        current = lifecycle(rows, code)
        publication, console_checks = publication_checks(app, rows)
        if publication['kind'] == 'firstProduction':
            first_release = dict(identity, status='blocked', releaseLifecycleState=current, publication=publication,
                                 consoleUrl=CONSOLE, consoleChecks=console_checks,
                                 reason='First publication cannot use a managed-publishing hold. Complete this release in Play Console.')
            if not current or current == LIFECYCLE + 'DRAFT' or not app.get('artifact'):
                return first_release
        else:
            submit_guard(app)
    with state_file(root, package) as (pointer, state):
        fingerprint = intent(app, images)
        if action == 'submit':
            owns_attempt = (state.get('actor') == api.actor and state.get('intent') == fingerprint
                            and state.get('commitAttempted'))
            if first_release and not owns_attempt:
                return first_release
            artifact_sha = digest(local_file(root, app['artifact']))
            if current and current != LIFECYCLE + 'DRAFT':
                if owns_attempt and state.get('artifactSha256') == artifact_sha:
                    return dict(receipt(current), **identity)
                if first_release:
                    return first_release
                return dict(identity, status='blocked', releaseLifecycleState=current,
                            reason='This version already has a release with no matching local submission receipt.')
            if state.get('committed') and state.get('intent') == fingerprint:
                return dict(receipt(current), committed=True, **identity)
        eid, transient = edit_for(api, action, pointer, state, fingerprint)
        base = 'edits/' + quote(eid, safe='')
        try:
            if action == 'upload':
                result, _, _ = stage_release(api, app, base, artifact_file, digest(artifact_file), release_spec(app))
            else:
                write = action == 'apply'
                checked = {'listingFields': {}, 'images': {}, 'products': {}}
                listing = listing_diff(api, app, base, images, write, checked)
                products = google_products.reconcile(api, package, app.get('purchases', []), write, checked['products'])
                result = {'status': 'applied' if write else 'verified', 'listingsAndImages': listing,
                          'products': products, 'scope': 'committed snapshot' if transient else 'uncommitted Play edit',
                          'productScope': 'Google Play monetization catalogue', 'manualChecks': MANUAL}
                if not write:
                    result.update(identity)
                    result['checked'] = checked
                    mismatch = listing + products + verify_release(api, app, base, root, checked)
                    if mismatch:
                        result.update(status='blocked' if action == 'submit' else 'partial', differences=mismatch)
                        return result
                if action == 'submit':
                    promote(api, app, base, pointer, state, artifact_sha)
                    api.call('POST', base + ':validate')
                    state['commitAttempted'] = True
                    save(pointer, state)
                    api.call('POST', base + ':commit', params={'changesInReviewBehavior': 'ERROR_IF_IN_REVIEW'})
                    state.pop('id')
                    state['committed'] = True
                    save(pointer, state)
                    try:
                        current = lifecycle(summaries(api, track), code)
                    except PlayError:
                        current = None
                    return dict(receipt(current), committed=True, **identity)
                if action == 'verify' and app.get('versionCode'):
                    result['releaseLifecycleState'] = lifecycle(summaries(api, track), code)
            if not transient:
                result['edit'] = {'id': eid, 'expiryTimeSeconds': state.get('expiryTimeSeconds')}
            return result
        finally:
            if transient:
                api.call('DELETE', base)


def valid_package_name(package):
    return isinstance(package, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+', package) is not None


def execute(action, manifest, root, credentials):
    app = manifest['platforms']['google']
    gaps = []
    package = app.get('packageName')
    try:
        valid_package = valid_package_name(package)
        if not valid_package:
            gaps.append('Provide a valid Google Play packageName.')
            if action != 'plan':
                raise PlayError(gaps[0])
        if action not in ('plan', 'connect', 'apply', 'upload', 'verify', 'readiness', 'submit'):
            raise PlayError('Unknown Google Play operation.')
        if action == 'connect':
            return do_online(action, app, root, PlayClient(credentials, app['packageName']), {})
        artifact_file = None
        artifact = None
        artifact_error = None
        invalid_inputs = []
        if action == 'upload' or (action in ('plan', 'readiness') and app.get('artifact') and valid_package):
            try:
                artifact_file, artifact = inspect_artifact(app, root)
            except PlayError as error:
                if action == 'upload':
                    raise
                artifact_error = str(error)
                if action == 'plan':
                    invalid_inputs.append(artifact_error)
                    gaps.append(artifact_error)
        if action == 'readiness':
            return readiness(PlayClient(credentials, package), app, artifact, artifact_error)
        try:
            images = inventory(app, root)
        except PlayError as error:
            if action != 'plan':
                raise
            gaps.append(str(error))
            images = {}
        ids = set()
        for product in app.get('purchases', []):
            try:
                if product.get('productId') in ids:
                    raise PlayError('Google Play product IDs must be unique.')
                if product.get('productId'):
                    ids.add(product['productId'])
                google_products.configuration(product)
            except PlayError as error:
                if action != 'plan':
                    raise
                gaps.append(str(error))
        if action == 'plan':
            publication, console_checks = publication_checks(app)
            return {'status': 'blocked' if invalid_inputs else 'planned', 'packageName': package,
                    'track': app.get('track', 'production'), 'gaps': gaps, 'invalidInputs': invalid_inputs,
                    'locales': {lang: list(text_fields(listing, TEXT)) for lang, listing in app.get('locales', {}).items()},
                    'images': {'/'.join(key): [h for _, h in files] for key, files in images.items()},
                    'productIds': sorted(ids), 'details': list(details(app)), 'artifact': app.get('artifact'),
                    'artifactInspection': artifact, 'reviewChecks': review_checks(app, artifact),
                    'publication': publication, 'consoleUrl': CONSOLE, 'consoleChecks': console_checks,
                    'scope': 'offline local inventory', 'manualChecks': MANUAL}
        result = do_online(action, app, root, PlayClient(credentials, package), images, artifact_file)
        if action == 'upload':
            result['artifactInspection'] = artifact
        return result
    except PlayError as error:
        return {'status': 'blocked', 'reason': str(error)}
