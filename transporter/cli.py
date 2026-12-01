"""Command line entry point shared by the distribution skill and its operator."""
from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from pathlib import Path

from . import assets, context
from .inputs import validate_listing


STORES = ('apple', 'google')
ACTIONS = ('plan', 'connect', 'apply', 'verify', 'upload', 'submit')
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
            'submit': 'Send the specified version for store review with a publication hold',
        }[name])
        group.add_argument('--manifest', type=Path, default=Path('distribution.json'))
        group.add_argument('--store', choices=STORES, action='append', help='Repeat to select both stores')
        if name not in ('intake', 'plan'):
            group.add_argument('--profile', type=Path, help='Private account profile outside the product repository')
        if name == 'verify':
            group.add_argument('--for-review', action='store_true',
                               help='Check release readiness and identify steps that require a store console')
            group.add_argument('--receipt', type=Path, metavar='FILE',
                               help='Save the --for-review report to a new JSON file')
    group = commands.add_parser('asset', help='Validate or stage a real store image')
    group.add_argument('source', type=Path)
    group.add_argument('--store', choices=STORES, required=True)
    group.add_argument('--kind', required=True)
    group.add_argument('--output', type=Path)
    group.add_argument('--size', metavar='WIDTHxHEIGHT')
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
    if profile.is_relative_to(root):
        raise ValueError('Keep the private account profile outside the product repository')
    return mapping(json.loads(profile.read_text(encoding='utf-8')), 'account profile')


def credentials_for(store, profile, root):
    result = {key: os.environ[var] for key, var in ENV_FIELDS[store].items() if os.environ.get(var)}
    result.update(mapping(profile.get(store, {}), store + ' account profile'))
    missing = [key for key in ENV_FIELDS[store] if not result.get(key)]
    if missing:
        raise ValueError('Configure ' + ', '.join(missing) + ' in the account profile or environment')
    key = 'keyPath' if store == 'apple' else 'serviceAccountPath'
    file = Path(result[key]).expanduser()
    if not file.is_absolute() or not file.is_file() or file.resolve().is_relative_to(root):
        raise ValueError('Supply an absolute path to a readable credential file outside the project')
    result[key] = str(file.resolve())
    return result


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


def run_stores(args):
    path = args.manifest.resolve(strict=True)
    manifest = manifest_at(path)
    root = path.parent
    platforms = manifest['platforms']
    selected = list(dict.fromkeys(args.store or platforms))
    if not selected:
        raise ValueError('Select a store and add its product configuration under platforms')
    online = args.action not in ('plan', 'intake')
    action = 'readiness' if args.action == 'verify' and getattr(args, 'for_review', False) else args.action
    profile = get_profile(args.profile or os.getenv('VB_TRANSPORTER_PROFILE'), root) if online else {}
    stores = {}
    for store in selected:
        try:
            if store not in platforms:
                raise ValueError(f'Add the {store} product configuration to platforms first')
            app = mapping(platforms[store], 'platform')
            if args.action == 'intake':
                result = intake(store, app, manifest)
            else:
                if args.action in ('plan', 'apply', 'submit'):
                    validate_listing(store, app)
                auth = credentials_for(store, profile, root) if online else {}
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


def dispatch(args):
    if args.action == 'asset':
        return asset_action(args)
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
    if receipt and not args.for_review:
        raise ValueError('--receipt requires --for-review')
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
