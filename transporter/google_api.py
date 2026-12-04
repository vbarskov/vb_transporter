"""Small transport for the Play Developer API; credential material stays in memory."""
import hashlib
import json
import mimetypes
import re
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import quote


class PlayError(RuntimeError):
    def __init__(self, message, *, status_code=None, api_message=None):
        super().__init__(message)
        self.status_code = status_code
        self.api_message = api_message


def upload_content_type(file):
    if file.suffix.lower() == '.aab':
        return 'application/octet-stream'
    return mimetypes.guess_type(str(file))[0] or 'application/octet-stream'


class PlayClient:
    def __init__(self, credentials, package):
        try:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2.service_account import Credentials
        except ImportError:
            raise PlayError("Install google-auth[requests] in the Python environment for Google Play online operations.") from None
        try:
            info = json.loads(Path(credentials['serviceAccountPath']).expanduser().read_text())
            if info.get('type') != 'service_account' or info.get('token_uri') != 'https://oauth2.googleapis.com/token':
                raise ValueError()
            auth = Credentials.from_service_account_info(
                info, scopes=['https://www.googleapis.com/auth/androidpublisher'])
            self.session = AuthorizedSession(auth, max_refresh_attempts=0)
            self.actor = hashlib.sha256(auth.service_account_email.encode()).hexdigest()
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            raise PlayError("Provide the path to a readable Google service-account JSON key with Google's OAuth token URI.") from None
        self.base = '/androidpublisher/v3/applications/' + quote(package, safe='') + '/'

    def call(self, method, path, *, body=None, media=None, params=None):
        from google.auth.exceptions import GoogleAuthError
        from requests.exceptions import RequestException

        host = 'https://androidpublisher.googleapis.com'
        url = host + ('/upload' if media else '') + self.base + path
        headers = {}
        if media:
            params = dict(params or {}, uploadType='media')
            headers['Content-Type'] = upload_content_type(media)
        try:
            with (media.open('rb') if media else nullcontext(None)) as data:
                response = self.session.request(method, url, json=body, data=data, params=params, headers=headers,
                                                timeout=(15, 300), allow_redirects=False)
        except (OSError, GoogleAuthError, RequestException):
            raise PlayError("Google Play authentication or transport failed. Inspect connectivity and key permissions, then retry.") from None
        if method == 'GET' and response.status_code == 404:
            return None
        if not 200 <= response.status_code < 300:
            reason = ''
            api_message = None
            try:
                error = response.json()['error']
                api_message = error.get('message')
                reasons = error.get('errors', []) + error.get('details', [])
                codes = [item.get('reason', '') for item in reasons]
                reason = ', '.join(x for x in codes if re.fullmatch(r'[a-zA-Z][a-zA-Z_0-9]{0,80}', x))
            except (ValueError, KeyError, AttributeError, TypeError):
                pass
            raise PlayError(f'Google Play {method} {path} returned HTTP {response.status_code} ({reason or "API error"}).',
                            status_code=response.status_code, api_message=api_message)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            raise PlayError("Google Play returned an unreadable response.") from None
