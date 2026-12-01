"""Read and verify a release Android App Bundle without building an APK."""

from __future__ import annotations

import binascii
import re
import shutil
import struct
import subprocess
import zlib
from pathlib import Path
from typing import BinaryIO
from zipfile import BadZipFile, ZipFile, ZipInfo


ANDROID_NAMESPACE = 'http://schemas.android.com/apk/res/android'
BASE_MANIFEST = 'base/manifest/AndroidManifest.xml'
CONFIG_PATH = 'BundleConfig.pb'
METADATA_LIMIT = 2 * 1024 * 1024
PAGE_16_KB = 16 * 1024
LIBRARY_PATH = re.compile(r'[^/]+/lib/(?:arm64-v8a|x86_64|riscv64|mips64)/[^/]+\.so\Z')
FEATURE_MANIFEST = re.compile(r'[^/]+/manifest/AndroidManifest\.xml\Z')
PACKAGE_NAME = re.compile(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+\Z')
PERMISSION_TAGS = {'uses-permission', 'uses-permission-sdk-23', 'uses-permission-sdk-m'}


def varint(data: bytes, start: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 64, 7):
        if start >= len(data) or (shift == 63 and data[start] > 1):
            break
        octet = data[start]
        start += 1
        value |= (octet & 127) << shift
        if octet < 128:
            return value, start
    raise ValueError('Malformed protobuf varint')


def protobuf(data: bytes) -> dict[int, list[bytes | int]]:
    fields: dict[int, list[bytes | int]] = {}
    start = 0
    while start < len(data):
        key, start = varint(data, start)
        number, wire_type = divmod(key, 8)
        if number == 0 or number >= 1 << 29:
            raise ValueError('Invalid protobuf field number')
        if wire_type == 0:
            value, start = varint(data, start)
            fields.setdefault(number, []).append(value)
            continue
        if wire_type == 2:
            length, start = varint(data, start)
        elif wire_type in (1, 5):
            length = 8 if wire_type == 1 else 4
        else:
            raise ValueError('Unsupported protobuf wire type')
        end = start + length
        if end > len(data):
            raise ValueError('Truncated protobuf field')
        if wire_type == 2:
            fields.setdefault(number, []).append(data[start:end])
        start = end
    return fields


def as_message(value: bytes | int) -> dict[int, list[bytes | int]]:
    if not isinstance(value, bytes):
        raise ValueError('Expected a protobuf message')
    return protobuf(value)


def message(fields: dict, number: int) -> dict:
    return as_message(fields.get(number, [b''])[-1])


def string(fields: dict, number: int) -> str:
    value = fields.get(number, [b''])[-1]
    if not isinstance(value, bytes):
        raise ValueError('Expected a protobuf string')
    try:
        return value.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError('Invalid UTF-8 in protobuf string') from None


def attribute_value(attribute: dict) -> int | str:
    # AAPT may omit the raw spelling for a compiled integer or string.
    raw = string(attribute, 3)
    if raw or 6 not in attribute:
        return raw
    compiled = message(attribute, 6)
    primitive = message(compiled, 7)
    for number in (6, 7):
        if number in primitive:
            value = primitive[number][-1]
            if not isinstance(value, int):
                raise ValueError('Expected a compiled protobuf integer')
            return value
    for number in (2, 3):
        if number in compiled:
            return string(message(compiled, number), 1)
    return raw


def xml_attributes(element: dict) -> dict[tuple[str, str], int | str]:
    attributes = {}
    for encoded in element.get(4, []):
        attribute = as_message(encoded)
        namespace, name = string(attribute, 1), string(attribute, 2)
        if namespace in ('', ANDROID_NAMESPACE):
            attributes[(namespace, name)] = attribute_value(attribute)
    return attributes


def integer(value: int | str | None) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        if re.fullmatch(r'[0-9]{1,10}', value):
            return int(value)
        if re.fullmatch(r'0[xX][0-9A-Fa-f]{1,8}', value):
            return int(value, 16)
    return None


def read_manifest(bundle: ZipFile, entry: ZipInfo) -> tuple[dict, list[str]]:
    root = message(protobuf(read_metadata(bundle, entry)), 1)
    if string(root, 3) != 'manifest' or string(root, 2):
        raise ValueError('Expected an Android manifest root element')
    result = {}
    permissions = []
    if entry.filename == BASE_MANIFEST:
        attrs = xml_attributes(root)
        result = {
            'packageName': attrs.get(('', 'package')),
            'versionCode': integer(attrs.get((ANDROID_NAMESPACE, 'versionCode'))),
            'versionName': attrs.get((ANDROID_NAMESPACE, 'versionName')),
            'minSdk': None,
            'targetSdk': None,
        }
        package = result['packageName']
        if not isinstance(package, str) or not PACKAGE_NAME.fullmatch(package):
            raise ValueError('Missing or invalid package name in the base manifest')
        version_code = result['versionCode']
        if version_code is None or not 1 <= version_code <= 2_100_000_000:
            raise ValueError('Missing or invalid versionCode in the base manifest')
        if result['versionName'] is not None:
            result['versionName'] = str(result['versionName'])
    for encoded in root.get(5, []):
        child = message(as_message(encoded), 1)
        if string(child, 2):
            continue
        tag = string(child, 3)
        if tag in PERMISSION_TAGS:
            permission = xml_attributes(child).get((ANDROID_NAMESPACE, 'name'))
            if isinstance(permission, str) and permission:
                permissions.append(permission)
        elif tag == 'uses-sdk' and entry.filename == BASE_MANIFEST:
            attrs = xml_attributes(child)
            result['minSdk'] = integer(attrs.get((ANDROID_NAMESPACE, 'minSdkVersion')))
            result['targetSdk'] = integer(attrs.get((ANDROID_NAMESPACE, 'targetSdkVersion')))
    return result, permissions


def read_metadata(bundle: ZipFile, entry: ZipInfo) -> bytes:
    if entry.file_size > METADATA_LIMIT:
        raise ValueError('Bundle manifest or configuration exceeds the 2 MiB metadata limit')
    return bundle.read(entry)


def read_elf_alignment(library: BinaryIO, file_size: int) -> bool:
    header = library.read(64)
    if len(header) != 64 or header[:5] != b'\x7fELF\x02' or header[5] not in (1, 2):
        raise ValueError('Expected a 64-bit ELF header')
    byte_order = '<' if header[5] == 1 else '>'
    fields = struct.unpack(byte_order + '16sHHIQQQIHHHHHH', header)
    table_start, header_size, count = fields[5], fields[9], fields[10]
    if (header_size != 56 or not 1 <= count <= 1024 or not 64 <= table_start <= 1024 * 1024
            or table_start + header_size * count > file_size):
        raise ValueError('Invalid ELF program header table')
    library.seek(table_start)
    table = library.read(header_size * count)
    if len(table) != header_size * count:
        raise ValueError('Truncated ELF program header table')
    has_loadable_segment = False
    aligned = True
    for kind, _, offset, address, _, segment_size, memory_size, alignment in struct.iter_unpack(
        byte_order + 'IIQQQQQQ', table
    ):
        if kind != 1:
            continue
        has_loadable_segment = True
        if offset + segment_size > file_size or memory_size < segment_size:
            raise ValueError('Invalid ELF loadable segment')
        if alignment < PAGE_16_KB or alignment & (alignment - 1) or (offset - address) % PAGE_16_KB:
            aligned = False
    if not has_loadable_segment:
        raise ValueError('ELF has no loadable segments')
    return aligned


def native_alignment(bundle: ZipFile, entries: dict[str, ZipInfo], config: dict) -> dict:
    optimizations = message(config, 2)
    native = message(optimizations, 2)
    uncompressed = bool(native.get(1, [0])[-1]) if 2 in optimizations else None
    page = {1: 4096, 2: PAGE_16_KB, 3: 65536}.get(native.get(2, [0])[-1])
    library_paths = sorted(path for path in entries if LIBRARY_PATH.fullmatch(path))
    misaligned = []
    for path in library_paths:
        with bundle.open(entries[path]) as library:
            try:
                aligned = read_elf_alignment(library, entries[path].file_size)
            except ValueError as error:
                raise ValueError(f'Cannot verify 16 KB alignment for {path!r}. {error}') from None
        if not aligned:
            misaligned.append(path)
    if not library_paths:
        status = 'notApplicable'
    elif misaligned or (uncompressed and page == 4096):
        status = 'incompatible'
    elif uncompressed is False or (uncompressed and page is not None and page >= PAGE_16_KB):
        status = 'compatible'
    else:
        status = 'unconfirmed'
    return {
        'status': status,
        'nativeLibraryCount': len(library_paths),
        'uncompressedNativeLibraries': uncompressed,
        'bundlePageAlignment': page,
        'misalignedLibraries': misaligned,
    }


def run_java_tool(name: str, arguments: list[str]) -> subprocess.CompletedProcess:
    executable = shutil.which(name)
    if executable is None:
        raise ValueError(f'{name} is unavailable. Install a JDK and add its bin directory to PATH.')
    try:
        return subprocess.run(
            [executable, '-J-Duser.language=en', '-J-Duser.country=US', *arguments],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors='replace', timeout=120, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(f'{name} could not check the AAB. Verify the JDK installation and try again.') from None


def verify_signature(path: Path) -> dict:
    artifact = str(path.resolve())
    verification = run_java_tool('jarsigner', ['-verify', '-strict', artifact])
    lines = [line.strip() for line in verification.stdout.splitlines()]
    verified = verification.returncode == 0 and 'jar verified.' in lines
    if verification.returncode == 4 and 'jar verified, with signer errors.' in lines and 'Error:' in lines:
        # Android upload certificates are often self-signed. Ignore only trust-root errors
        # associated with that case, and reject unsigned entries, expiration and other errors.
        errors = [line for line in lines[lines.index('Error:') + 1:] if line]
        if 'Warning:' in errors:
            errors = errors[:errors.index('Warning:')]
        elif 'Re-run with the -verbose and -certs options for more details.' in errors:
            errors = errors[:errors.index('Re-run with the -verbose and -certs options for more details.')]
        self_signed = 'This jar contains entries whose signer certificate is self-signed.'
        untrusted_root = 'This jar contains entries whose certificate chain is invalid. Reason: PKIX path building failed:'
        verified = self_signed in errors and all(line == self_signed or line.startswith(untrusted_root) for line in errors)
    if not verified:
        raise ValueError('AAB signature verification failed. Use an intact AAB signed with a valid upload key.')

    result: dict = {'verified': True}
    try:
        certificates = run_java_tool('keytool', ['-printcert', '-jarfile', artifact])
    except ValueError:
        return result
    if certificates.returncode == 0:
        fingerprints = []
        current_certificate = None
        for line in certificates.stdout.splitlines():
            line = line.strip()
            if line.endswith(':') and line.startswith('Certificate #'):
                current_certificate = line
            fingerprint = re.fullmatch(r'SHA256:\s*((?:[A-Fa-f0-9]{2}:){31}[A-Fa-f0-9]{2})', line)
            if current_certificate == 'Certificate #1:' and fingerprint:
                fingerprints.append(fingerprint[1].replace(':', '').upper())
        if fingerprints:
            result['certificateSha256'] = sorted(set(fingerprints))
    return result


def bundle_entries(bundle: ZipFile) -> dict[str, ZipInfo]:
    entries = {}
    for entry in bundle.infolist():
        if entry.is_dir():
            continue
        name = entry.filename
        if (name in entries or name != entry.orig_filename or '\\' in name
                or any(not part or part in ('.', '..') for part in name.split('/'))):
            raise ValueError('AAB archive has duplicate or invalid entry names')
        entries[name] = entry
    return entries


def inspect_aab(
    path: Path, expected_package: str, expected_version: int | str, expected_version_name: str | None = None,
) -> dict:
    version = integer(expected_version)
    if version is None or version <= 0:
        raise ValueError('Expected versionCode must be a positive integer')
    try:
        with ZipFile(path) as bundle:
            entries = bundle_entries(bundle)
            if BASE_MANIFEST not in entries or CONFIG_PATH not in entries:
                raise ValueError('AAB archive is missing the base manifest or BundleConfig.pb')
            result, permissions = read_manifest(bundle, entries[BASE_MANIFEST])
            if result['packageName'] != expected_package:
                raise ValueError(f'AAB package name is {result["packageName"]}. Expected {expected_package!r}.')
            if result['versionCode'] != version:
                raise ValueError(f'AAB versionCode is {result["versionCode"]}. Expected {version}.')
            if expected_version_name is not None and result['versionName'] != expected_version_name:
                raise ValueError('AAB versionName does not match the configured release version.')
            for name, entry in entries.items():
                if name != BASE_MANIFEST and FEATURE_MANIFEST.fullmatch(name):
                    _, feature_permissions = read_manifest(bundle, entry)
                    permissions.extend(feature_permissions)
            result['permissions'] = sorted(set(permissions))
            config = protobuf(read_metadata(bundle, entries[CONFIG_PATH]))
            result['alignment'] = native_alignment(bundle, entries, config)
    except (OSError, BadZipFile, RuntimeError, EOFError, NotImplementedError, binascii.Error, zlib.error):
        raise ValueError('Cannot read the AAB archive. Check the file path or export a new bundle.') from None
    result['signature'] = verify_signature(path)
    return result
