"""Small authenticated App Store Connect JSON:API client."""
import base64
import json
import re
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ORIGIN = "https://api.appstoreconnect.apple.com"


def ref(kind, identifier):
    return {"data": {"type": kind, "id": identifier}}


def body(kind, attrs=None, relationships=None, identifier=None):
    data = {"type": kind}
    if attrs:
        data["attributes"] = attrs
    if relationships:
        data["relationships"] = relationships
    if identifier:
        data["id"] = identifier
    return {"data": data}


def first(rows, label):
    if len(rows) > 1:
        raise ValueError(f"Multiple Apple records match {label}; resolve the ambiguity in App Store Connect.")
    return rows[0] if rows else None


def attrs(row):
    return row.get("attributes", {})


def changed(row, desired):
    return {k: v for k, v in desired.items() if attrs(row).get(k) != v}


def project_file(root, name):
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise ValueError("Expected a manifest-relative Apple asset path.")
    file = (root / name).resolve()
    try:
        file.relative_to(root.resolve())
    except ValueError:
        raise ValueError("Apple asset path resolves outside the manifest directory.") from None
    if not file.is_file() or file.stat().st_size == 0:
        raise ValueError(f"Missing or empty Apple asset: {name}")
    return file


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def jose_signature(der):
    # P-256 signatures are a short DER sequence containing two positive INTEGERs.
    if len(der) < 8 or der[:1] != b"\x30" or der[1] != len(der) - 2:
        raise RuntimeError("Invalid ES256 signature from OpenSSL.")
    pos = 2
    result = bytearray()
    for _ in range(2):
        if pos + 2 > len(der) or der[pos] != 2:
            raise RuntimeError("Invalid ES256 signature component.")
        size = der[pos + 1]
        part = der[pos + 2:pos + 2 + size]
        if len(part) != size or not part or len(part.lstrip(b"\0")) > 32:
            raise RuntimeError("Invalid ES256 signature size.")
        result.extend(part.lstrip(b"\0").rjust(32, b"\0"))
        pos += size + 2
    if pos != len(der):
        raise RuntimeError("Invalid trailing ES256 signature data.")
    return bytes(result)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def error_code(error):
    code = error.get("code") if isinstance(error, dict) else None
    if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_.-]{1,100}", code):
        return code
    return None


def associated_error_codes(errors, depth=0):
    if depth >= 5 or not isinstance(errors, list):
        return
    for error in errors[:20]:
        code = error_code(error)
        if code:
            yield code
        meta = error.get("meta") if isinstance(error, dict) else None
        grouped = meta.get("associatedErrors") if isinstance(meta, dict) else None
        if isinstance(grouped, dict):
            for group in grouped.values():
                yield from associated_error_codes(group, depth + 1)


class ApiError(RuntimeError):
    def __init__(self, status, code, associated_codes=()):
        self.status = status
        self.code = code
        self.associated_codes = associated_codes
        codes = (code, *associated_codes)
        message = f"App Store Connect HTTP {status} ({', '.join(codes)})"
        if "STATE_ERROR.APP_DATA_USAGES_REQUIRED" in codes:
            message += ". Open the app in App Store Connect and publish the answers under App Privacy before submitting."
        super().__init__(message)


class Client:
    def __init__(self, credentials):
        if not all(credentials.get(k) for k in ("issuerId", "keyId", "keyPath")):
            raise ValueError("Configure the Apple team key issuerId, keyId and external keyPath.")
        self.credentials = credentials
        self.opener = build_opener(NoRedirect)
        self.token = None
        self.expiry = 0

    def bearer(self):
        now = int(time.time())
        if now < self.expiry - 30 and self.token:
            return self.token
        header = {"alg": "ES256", "kid": self.credentials["keyId"], "typ": "JWT"}
        claims = {"iss": self.credentials["issuerId"], "iat": now, "exp": now + 600,
                  "aud": "appstoreconnect-v1"}
        signing_input = b".".join(b64(json.dumps(v, separators=(",", ":")).encode())
                                  for v in (header, claims))
        key = Path(self.credentials["keyPath"]).expanduser().resolve()
        if not key.is_file():
            raise ValueError("The configured Apple keyPath does not identify a readable key file.")
        try:
            run = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key), "-passin", "pass:"],
                                 input=signing_input, capture_output=True, check=False, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("Unable to start or complete OpenSSL signing.") from None
        if run.returncode:
            raise RuntimeError("Unable to sign with the configured Apple team key.")
        self.token = (signing_input + b"." + b64(jose_signature(run.stdout))).decode()
        self.expiry = claims["exp"]
        return self.token

    def request(self, method, path, payload=None, params=None):
        url = ORIGIN + path if path.startswith("/") else path
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.netloc) != ("https", "api.appstoreconnect.apple.com"):
            raise ValueError("Unexpected origin in App Store Connect API response.")
        if params:
            url += "?" + urlencode(params)
        data = json.dumps(payload).encode() if payload is not None else None
        req = Request(url, data=data, method=method, headers={
            "Authorization": "Bearer " + self.bearer(), "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=90) as response:
                raw = response.read()
            return json.loads(raw) if raw else {}
        except HTTPError as exc:
            code = "REQUEST_FAILED"
            associated = []
            try:
                errors = json.loads(exc.read(256 * 1024))["errors"]
                code = error_code(errors[0]) or code
                for candidate in associated_error_codes(errors):
                    if candidate != code and candidate not in associated:
                        associated.append(candidate)
                    if len(associated) == 12:
                        break
            except (KeyError, IndexError, ValueError, TypeError, RecursionError):
                pass
            raise ApiError(exc.code, code, tuple(associated)) from None
        except (OSError, URLError, ValueError):
            raise RuntimeError("App Store Connect network or response error. Recheck the resource before retrying.") from None

    def get(self, path, optional=False):
        try:
            return self.request("GET", path)["data"]
        except ApiError as exc:
            if exc.status == 404 and optional:
                return None
            raise

    def list(self, path, params=None):
        rows = []
        page = self.request("GET", path, params=params)
        while True:
            rows.extend(page["data"])
            nxt = page.get("links", {}).get("next")
            if not nxt:
                return rows
            page = self.request("GET", nxt)

    def create(self, path, kind, attributes=None, relationships=None):
        return self.request("POST", path, body(kind, attributes, relationships))["data"]

    def update(self, path, row, attributes, relationships=None):
        endpoint = path + "/" + row["id"]
        data = body(row["type"], attributes, relationships, row["id"])
        return self.request("PATCH", endpoint, data)["data"]

    def transfer(self, file, operations):
        expected = 0
        with file.open("rb") as stream:
            for op in sorted(operations or [], key=lambda entry: entry["offset"]):
                length = op["length"]
                if (op["method"] != "PUT" or urlsplit(op["url"]).scheme != "https"
                        or op["offset"] != expected or length <= 0):
                    raise RuntimeError("Unexpected Apple asset upload operation.")
                chunk = stream.read(length)
                if len(chunk) != length:
                    raise RuntimeError("Apple upload length differs from the local file.")
                headers = {item["name"]: item["value"] for item in op["requestHeaders"]}
                req = Request(op["url"], data=chunk, headers=headers, method="PUT")
                try:
                    with self.opener.open(req, timeout=180) as response:
                        response.read()
                except OSError:
                    raise RuntimeError("Apple asset transfer failed. Re-run apply to resume the reservation.") from None
                expected += length
        if expected != file.stat().st_size:
            raise RuntimeError("Apple upload operations do not cover the complete file.")
