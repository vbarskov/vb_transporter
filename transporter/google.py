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
from urllib.parse import quote

from . import google_products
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
    if current and state.get('intent') != fingerprint:
        if action not in ('apply', 'upload'):
            raise PlayError('The manifest or local assets changed. Stage the current manifest with apply and upload.')
        current = None
    expires = state.get('expiryTimeSeconds')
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


def find_bundle(api, base, code):
    response = api.call('GET', base + '/bundles') or {}
    return next((b for b in response.get('bundles', []) if str(b['versionCode']) == code), None)


def release_notes(app):
    notes = dict(app.get('releaseNotes') or {})
    for lang, listing in app.get('locales', {}).items():
        if listing.get('releaseNotes') is not None:
            notes[lang] = listing['releaseNotes']
    return [{'language': lang, 'text': t} for lang, t in sorted(notes.items()) if t is not None]


def release_spec(app):
    new = {'versionCodes': [version_code(app)], 'status': 'draft'}
    if app.get('releaseName'):
        new['name'] = app['releaseName']
    notes = release_notes(app)
    if notes:
        new['releaseNotes'] = notes
    return new


def draft(api, app, base, root):
    code = version_code(app)
    file = local_file(root, app.get('artifact'))
    if file.suffix.lower() != '.aab':
        raise PlayError('Provide a signed .aab as the Google Play artifact.')
    expected = digest(file)
    track_path = base + '/tracks/' + quote(app.get('track', 'production'), safe='')
    track = api.call('GET', track_path)
    if track is None:
        raise PlayError('Create the requested track in Play Console before staging.')
    releases = track.get('releases', [])
    match = None
    for existing in releases:
        if code in existing.get('versionCodes', []):
            if existing['status'] != 'draft' or existing['versionCodes'] != [code]:
                raise PlayError('The versionCode already belongs to another release configuration.')
            match = existing
        elif existing.get('status') == 'draft':
            raise PlayError('The track contains another draft. Resolve it in Play Console before staging.')
    remote = find_bundle(api, base, code)
    if remote is None:
        remote = api.call('POST', base + '/bundles', media=file)
    if str(remote.get('versionCode')) != code or remote.get('sha256', '').lower() != expected:
        raise PlayError('Uploaded bundle versionCode or SHA-256 differs from the manifest and local artifact.')
    desired = dict(match or {})
    wanted = release_spec(app)
    if 'releaseNotes' in wanted and match:
        old_notes = {n['language']: n for n in match.get('releaseNotes', [])}
        old_notes.update({n['language']: n for n in wanted['releaseNotes']})
        wanted['releaseNotes'] = list(old_notes.values())
    desired.update(wanted)
    if desired != match:
        api.call('PUT', track_path, body={'track': track['track'],
                                         'releases': [r for r in releases if r is not match] + [desired]})
    return {'status': 'uploaded', 'scope': 'uncommitted Play edit', 'versionCode': code, 'sha256': expected}


def summaries(api, track):
    response = api.call('GET', 'tracks/' + quote(track, safe='') + '/releases')
    if response is None:
        raise PlayError('Play app or track is unavailable. Check the package, service-account permissions and Console bootstrap upload.')
    return response.get('releases', [])


def lifecycle(rows, code):
    for row in rows:
        if any(str(a.get('versionCode')) == code for a in row.get('activeArtifacts', [])):
            return row.get('releaseLifecycleState')
    return None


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
    if app.get('track', 'production') != 'production':
        raise PlayError('Automated review with a manual publication hold is supported on the production track.')
    if review.get('managedPublishingConfirmed') is not True or review.get('pendingChangesChecked') is not True:
        raise PlayError('In Publishing overview, confirm managed publishing is ON and all pending changes belong to this submission. Record both attestations in google.review.')
    if not app.get('artifact'):
        raise PlayError('Provide the signed AAB and stage it using upload before submit.')


def do_online(action, app, root, api, images):
    track = app.get('track', 'production')
    package = app['packageName']
    if action == 'connect':
        summaries(api, track)
        return {'status': 'connected', 'packageName': package, 'track': track, 'scope': 'read access to the specified Play track'}
    with state_file(root, package) as (pointer, state):
        fingerprint = intent(app, images)
        code = str(app.get('versionCode', ''))
        if action == 'submit':
            submit_guard(app)
            artifact_sha = digest(local_file(root, app['artifact']))
            rows = summaries(api, track)
            current = lifecycle(rows, code)
            if current and current != LIFECYCLE + 'DRAFT':
                if (state.get('actor') == api.actor and state.get('intent') == fingerprint
                        and state.get('artifactSha256') == artifact_sha and state.get('commitAttempted')):
                    return receipt(current)
                return {'status': 'blocked', 'releaseLifecycleState': current,
                        'reason': 'This version already has a release with no matching local submission receipt.'}
            if state.get('committed') and state.get('intent') == fingerprint:
                return dict(receipt(current), committed=True)
            if not any(r.get('releaseLifecycleState') == LIFECYCLE + 'PUBLISHED' for r in rows):
                raise PlayError('First publication cannot use a managed-publishing hold. Complete this release in Play Console.')
        eid, transient = edit_for(api, action, pointer, state, fingerprint)
        base = 'edits/' + quote(eid, safe='')
        try:
            if action == 'upload':
                result = draft(api, app, base, root)
            else:
                write = action == 'apply'
                checked = {'listingFields': {}, 'images': {}, 'products': {}}
                listing = listing_diff(api, app, base, images, write, checked)
                products = google_products.reconcile(api, package, app.get('purchases', []), write, checked['products'])
                result = {'status': 'applied' if write else 'verified', 'listingsAndImages': listing,
                          'products': products, 'scope': 'committed snapshot' if transient else 'uncommitted Play edit',
                          'productScope': 'Google Play monetization catalogue', 'manualChecks': MANUAL}
                if not write:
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
                    return dict(receipt(current), committed=True, versionCode=code)
                if action == 'verify' and app.get('versionCode'):
                    result['releaseLifecycleState'] = lifecycle(summaries(api, track), code)
            if not transient:
                result['edit'] = {'id': eid, 'expiryTimeSeconds': state.get('expiryTimeSeconds')}
            return result
        finally:
            if transient:
                api.call('DELETE', base)


def execute(action, manifest, root, credentials):
    app = manifest['platforms']['google']
    gaps = []
    package = app.get('packageName')
    try:
        if not isinstance(package, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+', package):
            gaps.append('Provide a valid Google Play packageName.')
            if action != 'plan':
                raise PlayError(gaps[0])
        if action not in ('plan', 'connect', 'apply', 'upload', 'verify', 'submit'):
            raise PlayError('Unknown Google Play operation.')
        if action == 'connect':
            return do_online(action, app, root, PlayClient(credentials, app['packageName']), {})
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
            return {'status': 'planned', 'packageName': package, 'track': app.get('track', 'production'), 'gaps': gaps,
                    'locales': {lang: list(text_fields(listing, TEXT)) for lang, listing in app.get('locales', {}).items()},
                    'images': {'/'.join(key): [h for _, h in files] for key, files in images.items()},
                    'productIds': sorted(ids), 'details': list(details(app)), 'artifact': app.get('artifact'),
                    'scope': 'offline local inventory', 'manualChecks': MANUAL}
        return do_online(action, app, root, PlayClient(credentials, app['packageName']), images)
    except PlayError as error:
        return {'status': 'blocked', 'reason': str(error)}
