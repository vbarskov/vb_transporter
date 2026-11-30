"""Local checks for declared listing fields before calling a store."""
from urllib.parse import urlsplit

LIMITS = {
    'apple': {'name': 30, 'subtitle': 30, 'promotionalText': 170, 'description': 4000},
    'google': {'title': 30, 'shortDescription': 80, 'fullDescription': 4000},
}


def validate_listing(store, app):
    locales = app.get('locales', {})
    if not isinstance(locales, dict):
        raise ValueError('locales must be a mapping of store language codes to listings')
    for locale, spec in locales.items():
        if not isinstance(spec, dict):
            raise ValueError(f'{locale} must contain a store listing')
        for field, limit in LIMITS[store].items():
            value = spec.get(field)
            if value is not None and (not isinstance(value, str) or len(value) > limit):
                raise ValueError(f'{locale}.{field} must be text up to {limit} characters')
        if store == 'apple':
            keywords = spec.get('keywords')
            if isinstance(keywords, list) and all(isinstance(k, str) for k in keywords):
                keywords = ','.join(keywords)
            if keywords is not None and (not isinstance(keywords, str) or len(keywords.encode('utf-8')) > 100):
                raise ValueError(f'{locale}.keywords must fit in 100 UTF-8 bytes')
            for field in ('supportUrl', 'privacyUrl', 'marketingUrl'):
                if spec.get(field):
                    parsed = urlsplit(spec[field])
                    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username:
                        raise ValueError(f'{locale}.{field} must be a public web page URL')
