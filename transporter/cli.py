"""Command line entry point shared by the distribution skill and its operator."""
from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from uuid import UUID

from . import accounts, assets, context
from .inputs import validate_listing
from .release_build import build_release


STORES = ('apple', 'google')
ACTIONS = ('plan', 'connect', 'apply', 'verify', 'upload', 'release-draft', 'submit')
ENV_FIELDS = {
    'apple': {'issuerId': 'ASC_ISSUER_ID', 'keyId': 'ASC_KEY_ID', 'keyPath': 'ASC_KEY_PATH'},
    'google': {'serviceAccountPath': 'GOOGLE_APPLICATION_CREDENTIALS'},
}
PRIVATE = {'privatekey', 'privatekeyid', 'accesstoken', 'refreshtoken', 'clientsecret',
           'password', 'demoaccountpassword', 'keypath', 'serviceaccountpath', 'reviewcontact'}


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest='action', required=True)
    for name in ('discover', 'init'):
        group = commands.add_parser(name, help='Read the product repository' if name == 'discover' else
                                   'Create distribution.json at the product root')
        group.add_argument('--project', type=Path, default=Path.cwd())
    for name in ('intake', *ACTIONS):
        group = commands.add_parser(name, help={
            'intake': 'List missing inputs for this product',
            'plan': 'Validate and inventory local inputs offline',
            'connect': 'Test access to the identified store record',
            'apply': 'Write the requested store fields and media',
            'verify': 'Read back store state and compare to the manifest',
            'upload': 'Upload the specified signed artifact',
            'release-draft': 'Save a store draft with the specified signed build and verify it',
            'submit': 'Send the specified version for store review with a publication hold',
        }[name])
        group.add_argument('--manifest', type=Path, default=Path('distribution.json'))
        group.add_argument('--store', choices=STORES, action='append', help='Repeat to select both stores')
        if name not in ('intake', 'plan'):
            credential_source = group.add_mutually_exclusive_group()
            credential_source.add_argument('--account', help='Use a named account instead of the product binding')
            credential_source.add_argument('--profile', type=Path,
                                           help='Use a private profile file outside the product repository')
        if name == 'verify':
            group.add_argument('--for-review', action='store_true',
                               help='Check release readiness and identify steps that require a store console')
            group.add_argument('--receipt', type=Path, metavar='FILE',
                               help='Save the --for-review report to a new JSON file')
        if name == 'release-draft':
            group.add_argument('--build', action='store_true', help='Run each selected project build recipe first')
            group.add_argument('--version', help='Override the target marketing version for the selected stores')
            group.add_argument('--build-number', help='Override the Apple build number')
            group.add_argument('--version-code', type=int, help='Override the Android version code')
            group.add_argument('--track', help='Override the Google Play track, e.g. production')
            group.add_argument('--ipa', metavar='FILE', help='Override the Apple artifact path relative to the manifest')
            group.add_argument('--aab', metavar='FILE', help='Override the Android artifact path relative to the manifest')
            group.add_argument('--allow-automatic-review', action='store_true',
                               help='Allow a Play draft commit that may send pending changes for review')
            group.add_argument('--receipt', type=Path, metavar='FILE', help='Save the draft result to a new JSON file')
    group = commands.add_parser('asset', help='Validate or stage a real store image')
    group.add_argument('source', type=Path)
    group.add_argument('--store', choices=STORES, required=True)
    group.add_argument('--kind', required=True)
    group.add_argument('--output', type=Path)
    group.add_argument('--size', metavar='WIDTHxHEIGHT')
    group = commands.add_parser('account', help='Configure named Apple and Google accounts')
    account_commands = group.add_subparsers(dest='account_action', required=True)
    account_commands.add_parser('list', help='List account names and their configured stores')
    setup = account_commands.add_parser('set', help='Set the credentials for one account and store')
    setup.add_argument('name')
    setup.add_argument('--store', choices=STORES, required=True)
    setup.add_argument('--issuer-id', help='Apple App Store Connect Issuer ID')
    setup.add_argument('--key-id', help='Apple App Store Connect Key ID')
    setup.add_argument('--team-id', help='Optional Apple Developer Team ID')
    setup.add_argument('--key-path', help='Absolute path to the Apple .p8 file to copy into the account')
    setup.add_argument('--service-account-path', help='Absolute path to the Google service account JSON file')
    interactive = account_commands.add_parser('setup', help='Set up an Apple account interactively')
    interactive.add_argument('name', help='Name of the private account profile')
    interactive.add_argument('--manifest', type=Path, help='Optionally bind the account to a product manifest')
    interactive.add_argument('--check', action='store_true', help='Check app access after saving the configuration')
    return cli


def mapping(value, label):
    if not isinstance(value, dict):
        raise ValueError(f'{label} must be a JSON object')
    return value


def check_public(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key.lower().replace('_', '').replace('-', '') in PRIVATE:
                raise ValueError('Remove private fields from the product manifest. Use an external account profile.')
            check_public(value)
    elif isinstance(obj, list):
        for value in obj:
            check_public(value)
    elif isinstance(obj, str) and 'PRIVATE KEY-----' in obj:
        raise ValueError('Private key material in the product manifest')


def manifest_at(path):
    manifest = mapping(json.loads(path.read_text(encoding='utf-8')), 'manifest')
    check_public(manifest)
    if manifest.get('schemaVersion') != 1:
        raise ValueError('Expected manifest schemaVersion 1')
    mapping(manifest.get('product'), 'product')
    platforms = mapping(manifest.get('platforms'), 'platforms')
    if set(platforms) - set(STORES):
        raise ValueError('Unsupported store in platforms')
    return manifest


def get_profile(path, root):
    if not path:
        return {}
    profile = Path(path).expanduser().resolve(strict=True)
    if root is not None and profile.is_relative_to(root):
        raise ValueError('Keep the private account profile outside the product repository')
    return accounts.read_account(profile)


def credentials_for(store, profile, root, *, use_environment=True):
    result = {}
    if use_environment:
        result.update({key: os.environ[var] for key, var in ENV_FIELDS[store].items() if os.environ.get(var)})
    result.update(mapping(profile.get(store, {}), store + ' account profile'))
    missing = [key for key in ENV_FIELDS[store] if not result.get(key)]
    if missing:
        source = 'account profile or environment' if use_environment else 'named account profile'
        raise ValueError('Configure ' + ', '.join(missing) + ' in the ' + source)
    key = 'keyPath' if store == 'apple' else 'serviceAccountPath'
    file = Path(result[key]).expanduser()
    if not file.is_absolute() or not file.is_file() or file.resolve().is_relative_to(root):
        raise ValueError('Supply an absolute path to a readable credential file outside the project')
    result[key] = str(file.resolve())
    return result


def store_credentials(args, store, app, root):
    if args.profile is not None:
        return credentials_for(store, get_profile(args.profile, root), root)
    if args.account is not None or 'account' in app:
        name = args.account if args.account is not None else app['account']
        path = accounts.account_path(name)
        try:
            profile = get_profile(path, root)
        except FileNotFoundError as exc:
            raise ValueError(f'Named account {name!r} is missing. Run account list or account set.') from exc
        return credentials_for(store, profile, root, use_environment=False)
    profile = get_profile(os.getenv('VB_TRANSPORTER_PROFILE'), root)
    return credentials_for(store, profile, root)


def intake(store, app, manifest):
    product = manifest['product']
    missing = []
    for field in (('bundleId', 'version') if store == 'apple' else ('packageName',)):
        if not app.get(field) and not (field == 'version' and product.get('version')):
            missing.append(field)
    listings = app.get('locales') or {}
    if not listings:
        missing.append('target listing locales')
    for locale, spec in listings.items():
        fields = ('name', 'description', 'privacyUrl', 'supportUrl') if store == 'apple' else (
            'title', 'shortDescription', 'fullDescription')
        missing.extend(f'{locale}.{field}' for field in fields if not spec.get(field))
    # These values can already be present on the store. They are questions for a
    # complete release, not preconditions for a partial metadata update.
    unconfirmed = []
    for field in ('artifact', 'buildNumber' if store == 'apple' else 'versionCode'):
        if not app.get(field):
            unconfirmed.append(field)
    for locale, spec in listings.items():
        groups = spec.get('screenshots' if store == 'apple' else 'images') or {}
        has_screenshots = any(v for k, v in groups.items() if store == 'apple' or k.endswith('Screenshots'))
        if not has_screenshots:
            unconfirmed.append(f'{locale}.screenshots')
    if store == 'apple':
        for item in app.get('purchases') or []:
            if not item.get('reviewScreenshot'):
                unconfirmed.append(f'{item.get("productId")}.reviewScreenshot')
    return {'status': 'planned', 'missingLocalInputs': missing, 'unconfirmedReleaseInputs': unconfirmed,
            'credentialEnvironment': ENV_FIELDS[store], 'storeRecordChecked': False}


def adapter(store, action, manifest, root, credentials):
    module = importlib.import_module('.' + store, package=__package__)
    return module.execute(action, manifest, root, credentials)


def release_target(store, app, product, args):
    target = dict(app)
    configured_version = app.get('version') or product.get('version')
    if store == 'google':
        configured_version = app.get('versionName') or configured_version
    version = args.version or configured_version
    if not isinstance(version, str) or not version.strip():
        raise ValueError('Specify the marketing version with --version or in the manifest.')
    target['version'] = version
    if store == 'apple':
        if args.build_number is not None:
            target['buildNumber'] = args.build_number
        if args.ipa is not None:
            target['artifact'] = args.ipa
    else:
        target['versionName'] = version
        if args.version_code is not None:
            target['versionCode'] = args.version_code
        if args.aab is not None:
            target['artifact'] = args.aab
        if args.track is not None:
            target['track'] = args.track
        if not app.get('releaseName') or version != configured_version:
            target['releaseName'] = version
    return target


def release_draft(store, manifest, target, root, auth, args):
    if args.build:
        target['artifact'] = build_release(store, target, root).relative_to(root).as_posix()
    if store == 'google':
        from .google import draft

        return draft(target, root, auth, allow_automatic_review=args.allow_automatic_review)
    selected = {**manifest, 'platforms': {**manifest['platforms'], store: target}}
    return adapter(store, 'draft', selected, root, auth)


def run_stores(args):
    path = args.manifest.resolve(strict=True)
    manifest = manifest_at(path)
    root = path.parent
    platforms = manifest['platforms']
    selected = list(dict.fromkeys(args.store or platforms))
    if not selected:
        raise ValueError('Select a store and add its product configuration under platforms')
    if args.action == 'release-draft':
        if 'apple' not in selected and (args.ipa is not None or args.build_number is not None):
            raise ValueError('--ipa and --build-number require Apple to be selected.')
        if 'google' not in selected and (args.aab is not None or args.version_code is not None or args.track is not None or
                                         args.allow_automatic_review):
            raise ValueError('--aab, --version-code, --track and --allow-automatic-review require Google to be selected.')
        if args.version_code is not None and args.version_code < 1:
            raise ValueError('--version-code must be a positive integer.')
    online = args.action not in ('plan', 'intake')
    action = 'readiness' if args.action == 'verify' and getattr(args, 'for_review', False) else args.action
    stores = {}
    for store in selected:
        try:
            if store not in platforms:
                raise ValueError(f'Add the {store} product configuration to platforms first')
            app = mapping(platforms[store], 'platform')
            if args.action == 'intake':
                result = intake(store, app, manifest)
            elif args.action == 'release-draft':
                target = release_target(store, app, manifest['product'], args)
                auth = store_credentials(args, store, target, root)
                result = release_draft(store, manifest, target, root, auth, args)
            else:
                if args.action in ('plan', 'apply', 'submit'):
                    validate_listing(store, app)
                auth = store_credentials(args, store, app, root) if online else {}
                result = adapter(store, action, manifest, root, auth)
                if args.action == 'plan':
                    result['unconfirmedReleaseInputs'] = intake(store, app, manifest)['unconfirmedReleaseInputs']
                    if result.get('invalidInputs'):
                        result['status'] = 'blocked'
            stores[store] = result
        except (ValueError, OSError, RuntimeError) as exc:
            stores[store] = {'status': 'blocked', 'reason': str(exc)}
        except (TypeError, KeyError, AttributeError):
            stores[store] = {'status': 'blocked', 'reason': 'Unexpected manifest or store response shape. Check the store reference.'}
    return {'action': args.action, 'stores': stores}


def asset_action(args):
    if args.size and not args.output:
        raise ValueError('--size requires --output')
    if args.output:
        size = None
        if args.size:
            parts = args.size.lower().split('x')
            if len(parts) != 2 or not all(p.isdecimal() for p in parts):
                raise ValueError('Size must be WIDTHxHEIGHT')
            size = tuple(map(int, parts))
        return assets.prepare_asset(args.source, args.output, args.store, args.kind, size)
    errors = assets.validate_asset(args.source, args.store, args.kind)
    if errors:
        raise ValueError(', '.join(errors))
    return assets.inspect_asset(args.source)


def prompt(label, default=None):
    hint = f' [{default}]' if default else ''
    print(f'{label}{hint}: ', file=sys.stderr, end='', flush=True)
    try:
        return input().strip() or default or ''
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        raise ValueError('Apple account setup cancelled.') from None


def save_binding(path, previous, manifest):
    output = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            os.fchmod(output.fileno(), stat.S_IMODE(path.stat().st_mode))
            json.dump(manifest, output, indent=2, ensure_ascii=False)
            output.write('\n')
        if path.read_bytes() != previous:
            raise ValueError('The manifest changed during setup. The account is saved. Rerun setup to bind it.')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def setup_apple_account(args):
    if args.check and args.manifest is None:
        raise ValueError('--check requires --manifest for app access verification.')
    path = args.manifest.resolve(strict=True) if args.manifest else None
    root = path.parent if path else None
    if path:
        previous = path.read_bytes()
        manifest = manifest_at(path)
        app = mapping(manifest['platforms'].get('apple'), 'Apple platform configuration')
        if not app.get('bundleId'):
            raise ValueError('Set platforms.apple.bundleId in the product manifest.')
    profile_path = accounts.account_path(args.name).resolve()
    if root is not None and profile_path.is_relative_to(root):
        raise ValueError('Keep the private account profile outside the product repository.')
    profile = get_profile(profile_path, root) if profile_path.exists() else {}
    saved = mapping(profile.get('apple', {}), 'Apple account profile')

    issuer = prompt('App Store Connect Issuer ID', saved.get('issuerId'))
    try:
        issuer = str(UUID(issuer))
    except ValueError:
        raise ValueError('Enter the Issuer ID as a UUID from App Store Connect Team Keys.') from None
    key_id = prompt('App Store Connect Key ID', saved.get('keyId')).upper()
    if not re.fullmatch(r'[A-Z0-9]{10}', key_id):
        raise ValueError('Enter the 10-character Key ID from App Store Connect Team Keys.')
    team_id = prompt('Apple Developer Team ID (optional)', saved.get('teamId'))
    downloaded_key = Path.home() / 'Downloads' / f'AuthKey_{key_id}.p8'
    saved_key = saved.get('keyPath') if key_id == saved.get('keyId') else None
    if saved_key and not Path(saved_key).expanduser().is_file():
        saved_key = None
    key_default = saved_key or (str(downloaded_key) if downloaded_key.is_file() else None)
    key_path = accounts.credential_file(prompt('Path to the downloaded .p8 file (a private copy will be saved)',
                                              key_default))
    if key_path.suffix.lower() != '.p8':
        raise ValueError('Supply a .p8 file.')
    if root is not None and key_path.is_relative_to(root):
        raise ValueError('Keep the .p8 file outside the product repository.')
    fields = {'issuerId': issuer, 'keyId': key_id, 'keyPath': str(key_path)}
    if team_id:
        fields['teamId'] = team_id

    binding = {'account': args.name}
    if path and not app.get('appId'):
        app_id = prompt('Numeric Apple ID of the app (optional)')
        if app_id:
            if not re.fullmatch(r'[0-9]+', app_id):
                raise ValueError('Enter the numeric Apple ID from the app record in App Store Connect.')
            binding['appId'] = app_id
    accounts.save_account(args.name, 'apple', fields)
    result = {'status': 'configured', 'name': args.name, 'store': 'apple'}
    if path:
        if any(app.get(field) != value for field, value in binding.items()):
            app.update(binding)
            save_binding(path, previous, manifest)
        result.update(manifest=str(path), bundleId=app['bundleId'], appId=app.get('appId'))
    if args.check:
        connect = argparse.Namespace(action='connect', manifest=path, store=['apple'], account=args.name, profile=None)
        result['stores'] = run_stores(connect)['stores']
    return result


def account_action(args):
    if args.account_action == 'list':
        return {'accounts': accounts.list_accounts()}
    if args.account_action == 'setup':
        return setup_apple_account(args)
    fields = {
        'issuerId': args.issuer_id,
        'keyId': args.key_id,
        'teamId': args.team_id,
        'keyPath': args.key_path,
        'serviceAccountPath': args.service_account_path,
    }
    accounts.save_account(args.name, args.store, {key: value for key, value in fields.items() if value is not None})
    return {'status': 'configured', 'name': args.name, 'store': args.store}


def dispatch(args):
    if args.action == 'asset':
        return asset_action(args)
    if args.action == 'account':
        return account_action(args)
    if args.action in ('init', 'discover'):
        root = args.project.resolve(strict=True)
        destination = root / 'distribution.json'
        if args.action == 'init' and destination.exists():
            raise FileExistsError('distribution.json already exists. Use plan or edit the existing manifest.')
        discovery = context.discover(root)
        if args.action == 'discover':
            return discovery
        manifest = context.scaffold(root, discovery)
        check_public(manifest)
        payload = json.dumps(manifest, indent=2, ensure_ascii=False) + '\n'
        with destination.open('x', encoding='utf-8') as output:
            output.write(payload)
        return {'status': 'initialized', 'manifest': str(destination), 'stores': list(manifest['platforms'])}
    receipt = getattr(args, 'receipt', None)
    if receipt and args.action == 'verify' and not args.for_review:
        raise ValueError('--receipt requires --for-review with verify')
    if receipt and receipt.exists():
        raise FileExistsError('The receipt already exists. Choose a new output file.')
    result = run_stores(args)
    if receipt:
        with receipt.open('x', encoding='utf-8') as output:
            output.write(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
    return result


def main(argv=None):
    try:
        result = dispatch(parser().parse_args(argv))
        print(json.dumps(result, indent=2, ensure_ascii=False))
        stores = result.get('stores')
        if isinstance(stores, dict) and any(v['status'] in ('blocked', 'failed', 'partial') for v in stores.values()):
            return 2
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        print(json.dumps({'status': 'blocked', 'reason': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
