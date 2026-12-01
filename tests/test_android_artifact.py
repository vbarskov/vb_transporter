import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from transporter.android_artifact import inspect_aab


ANDROID = 'http://schemas.android.com/apk/res/android'


def varint(value):
    result = bytearray()
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def field(number, value):
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    data = value.encode() if isinstance(value, str) else value
    return varint(number << 3 | 2) + varint(len(data)) + data


def attribute(name, value, namespace=ANDROID):
    encoded = field(1, namespace) + field(2, name)
    if isinstance(value, int):
        return encoded + field(6, field(7, field(6, value)))
    return encoded + field(3, value)


def node(name, attributes=(), children=()):
    encoded = field(3, name)
    encoded += b''.join(field(4, item) for item in attributes)
    encoded += b''.join(field(5, item) for item in children)
    return field(1, encoded)


def manifest(package='com.example.reader', code=7, version='2.3', permissions=()):
    return node('manifest', [
        attribute('package', package, ''),
        attribute('versionCode', code),
        attribute('versionName', version),
    ], [
        node('uses-sdk', [attribute('minSdkVersion', 26), attribute('targetSdkVersion', 36)]),
        *(node('uses-permission', [attribute('name', name)]) for name in permissions),
    ])


def elf(alignment):
    identity = b'\x7fELF\x02\x01\x01' + bytes(9)
    header = struct.pack('<16sHHIQQQIHHHHHH', identity, 3, 183, 1, 0, 64, 0, 0, 64, 56, 1, 0, 0, 0)
    segment = struct.pack('<IIQQQQQQ', 1, 5, 0, 0, 0, 120, 120, alignment)
    return header + segment


class InspectBundleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'release.aab'
        sig = patch('transporter.android_artifact.verify_signature', return_value={'verified': True})
        self.verify = sig.start()
        self.addCleanup(sig.stop)

    def write(self, *, package='com.example.reader', code=7, extras=(), alignment=2, uncompressed=1):
        with ZipFile(self.path, 'w') as bundle:
            bundle.writestr('BundleConfig.pb', field(2, field(2, field(1, uncompressed) + field(2, alignment))))
            bundle.writestr('base/manifest/AndroidManifest.xml', manifest(package, code))
            for name, value in extras:
                bundle.writestr(name, value)

    def test_reads_compiled_manifest_and_feature_permission(self):
        permission = 'android.permission.FOREGROUND_SERVICE_MEDIA_PLAYBACK'
        feature = ('audio/manifest/AndroidManifest.xml', manifest(permissions=[permission]))
        library = ('audio/lib/arm64-v8a/libspeech.so', elf(16384))
        self.write(extras=[feature, library])
        result = inspect_aab(self.path, 'com.example.reader', '7', '2.3')
        self.assertEqual(result['packageName'], 'com.example.reader')
        self.assertEqual((result['versionCode'], result['versionName']), (7, '2.3'))
        self.assertEqual((result['minSdk'], result['targetSdk']), (26, 36))
        self.assertEqual(result['permissions'], [permission])
        self.assertEqual(result['signature'], {'verified': True})
        self.assertEqual(result['alignment']['bundlePageAlignment'], 16384)
        self.assertEqual(result['alignment']['status'], 'compatible')
        self.verify.assert_called_once_with(self.path)

    def test_rejects_mismatched_application_id_before_signature_check(self):
        self.write(package='com.example.old')
        with self.assertRaisesRegex(ValueError, 'package name'):
            inspect_aab(self.path, 'com.example.reader', 7)
        self.verify.assert_not_called()

    def test_rejects_mismatched_versions(self):
        self.write(code=8)
        with self.assertRaisesRegex(ValueError, 'versionCode'):
            inspect_aab(self.path, 'com.example.reader', 7)
        with self.assertRaisesRegex(ValueError, 'versionName'):
            inspect_aab(self.path, 'com.example.reader', 8, '2.4')

    def test_reports_16k_failures_and_missing_evidence(self):
        path = 'base/lib/arm64-v8a/libspeech.so'
        self.write(extras=[(path, elf(4096))])
        result = inspect_aab(self.path, 'com.example.reader', 7)
        self.assertEqual(result['alignment']['status'], 'incompatible')
        self.assertEqual(result['alignment']['misalignedLibraries'], [path])
        self.write(extras=[(path, elf(16384))], alignment=0)
        self.assertEqual(inspect_aab(self.path, 'com.example.reader', 7)['alignment']['status'], 'unconfirmed')
        self.write(extras=[(path, elf(16384))], alignment=1)
        self.assertEqual(inspect_aab(self.path, 'com.example.reader', 7)['alignment']['status'], 'incompatible')

    def test_compressed_native_libraries_do_not_need_zip_alignment(self):
        self.write(extras=[('base/lib/arm64-v8a/libspeech.so', elf(16384))], uncompressed=0, alignment=1)
        self.assertEqual(inspect_aab(self.path, 'com.example.reader', 7)['alignment']['status'], 'compatible')

    def test_rejects_invalid_archive_and_truncated_binary_manifest(self):
        self.path.write_bytes(b'Not a ZIP.')
        with self.assertRaisesRegex(ValueError, 'archive'):
            inspect_aab(self.path, 'com.example.reader', 7)
        with ZipFile(self.path, 'w') as bundle:
            bundle.writestr('BundleConfig.pb', b'')
            bundle.writestr('base/manifest/AndroidManifest.xml', b'\x0a\x7f')
        with self.assertRaisesRegex(ValueError, 'protobuf'):
            inspect_aab(self.path, 'com.example.reader', 7)


class VerifySignatureTests(unittest.TestCase):
    @patch('transporter.android_artifact.run_java_tool')
    def test_accepts_verified_self_signed_upload_certificate(self, run):
        from transporter.android_artifact import verify_signature

        run.side_effect = [
            subprocess.CompletedProcess([], 4, '''
jar verified, with signer errors.

Error:
This jar contains entries whose certificate chain is invalid. Reason: PKIX path building failed: unknown CA
This jar contains entries whose signer certificate is self-signed.

Warning:
This jar contains signatures that do not include a timestamp.
'''),
            subprocess.CompletedProcess([], 0, 'Signer #1:\nCertificate #1:\n SHA256: ' + ':'.join(['AB'] * 32)),
        ]
        result = verify_signature(Path('/tmp/release.aab'))
        self.assertEqual(result, {'verified': True, 'certificateSha256': ['AB' * 32]})
        self.assertIn('-strict', run.call_args_list[0].args[1])

    @patch('transporter.android_artifact.run_java_tool')
    def test_rejects_unsigned_and_expired_bundles(self, run):
        from transporter.android_artifact import verify_signature

        for result in (
            subprocess.CompletedProcess([], 0, 'jar is unsigned.'),
            subprocess.CompletedProcess([], 20, 'jar verified, with signer errors.'),
            subprocess.CompletedProcess([], 4, '''
jar verified, with signer errors.

Error:
This jar contains entries whose signer certificate is self-signed.
This jar contains entries whose signer certificate has expired.
'''),
        ):
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, 'signature'):
                run.return_value = result
                verify_signature(Path('/tmp/release.aab'))


if __name__ == '__main__':
    unittest.main()
