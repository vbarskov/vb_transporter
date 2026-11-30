"""Reconcile declared products using Google's monetization endpoints outside edits."""
from copy import deepcopy
import re

from .google_api import PlayError


TYPES = {
    'oneTimeProduct': ('oneTimeProducts', 'purchaseOptions'),
    'subscription': ('subscriptions', 'basePlans'),
}
ARRAY_KEYS = {
    'listings': 'languageCode', 'basePlans': 'basePlanId', 'purchaseOptions': 'purchaseOptionId',
    'regionalConfigs': 'regionCode', 'regionalPricingAndAvailabilityConfigs': 'regionCode',
    'regionalTaxConfigs': 'regionCode', 'regionalProductAgeRatingInfos': 'regionCode',
    'offerTags': 'tag',
}


def merge(remote, desired, field=''):
    """Merge keyed API collections, preserving undeclared entries and nested fields."""
    if isinstance(desired, dict):
        result = dict(remote or {})
        for key, value in desired.items():
            result[key] = merge(result.get(key), value, key)
        return result
    if isinstance(desired, list) and field in ARRAY_KEYS:
        key = ARRAY_KEYS[field]
        entries = {entry[key]: entry for entry in (remote or [])}
        seen = set()
        for entry in desired:
            if not isinstance(entry, dict) or not isinstance(entry.get(key), str) or entry[key] in seen:
                raise PlayError(f'Each {field} entry needs a distinct {key}.')
            seen.add(entry[key])
            entries[entry[key]] = merge(entries.get(entry[key]), entry)
        return list(entries.values())
    return desired


def configuration(item):
    kind = item.get('type')
    pid = item.get('productId', '')
    if kind not in TYPES or not isinstance(pid, str) or not re.fullmatch(r'[a-z0-9][a-z0-9._]*', pid):
        raise PlayError('Every purchase needs a valid productId and oneTimeProduct or subscription type.')
    endpoint, plans = TYPES[kind]
    allowed = {'listings', plans, 'taxAndComplianceSettings', 'restrictedPaymentCountries'}
    if kind == 'oneTimeProduct':
        allowed.add('offerTags')
    extra = set(item) - allowed - {'type', 'productId', 'regionsVersion'}
    if extra:
        raise PlayError(f'Unsupported Google Play product field in {pid}: {", ".join(sorted(extra))}.')
    fields = {key: item[key] for key in sorted(allowed & set(item))}
    if not fields or not isinstance(item.get('regionsVersion'), str) or not item['regionsVersion'].strip():
        raise PlayError(f'Provide regionsVersion and writable product fields for {pid}.')
    for key in ('listings', plans, 'offerTags'):
        if key in fields and not isinstance(fields[key], list):
            raise PlayError(f'{pid}.{key} must be an array.')
    merge({}, fields)
    if any('state' in part for part in fields.get(plans, [])):
        raise PlayError(f'Change purchase or base-plan activation separately in Play Console for {pid}.')
    return endpoint, plans, fields


def reconcile(api, package, items, write, checked):
    differences = []
    for item in items:
        endpoint, plans, fields = configuration(item)
        kind, pid = item['type'], item['productId']
        current = api.call('GET', f'{endpoint}/{pid}') or {}
        checked[pid] = {'present': bool(current), plans: {
            entry[ARRAY_KEYS[plans]]: entry.get('state') for entry in current.get(plans, [])}}
        merged = {key: merge(current.get(key), value, key) for key, value in fields.items()}
        changed = sorted(key for key in fields if merged[key] != current.get(key))
        if not changed:
            continue
        differences.append(f'{kind}/{pid} ({", ".join(changed)})')
        if write:
            resource = {key: deepcopy(merged[key]) for key in changed}
            for part in resource.get(plans, []):
                part.pop('state', None)
            resource.update(productId=pid, packageName=package)
            request = {kind: resource, 'allowMissing': not current, 'updateMask': ','.join(changed),
                       'regionsVersion': {'version': item['regionsVersion']}}
            api.call('POST', f'{endpoint}:batchUpdate', body={'requests': [request]})
    return differences
