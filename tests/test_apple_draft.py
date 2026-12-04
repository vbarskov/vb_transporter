import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

from transporter import apple
from transporter.apple_client import ref


def row(kind, identifier, **fields):
    return {"type": kind, "id": identifier, "attributes": fields}


class AppleDraftTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.manifest = {"platforms": {"apple": {
            "appId": "111", "bundleId": "org.example.app", "platform": "IOS",
            "version": "1.1", "buildNumber": "23", "locales": {
                "en-US": {"whatsNew": "Better reading", "description": "Do not apply"},
            },
        }}}
        self.app = row("apps", "111", bundleId="org.example.app")
        self.version = row("appStoreVersions", "current", platform="IOS", versionString="1.1",
                           appVersionState="PREPARE_FOR_SUBMISSION", releaseType="MANUAL")
        self.previous = row("appStoreVersions", "previous", platform="IOS", versionString="1.0",
                            appVersionState="READY_FOR_DISTRIBUTION")
        self.build = row("builds", "right-build", version="23", processingState="VALID")
        self.localized = row("appStoreVersionLocalizations", "en", locale="en-US", whatsNew="Old text",
                             description="Keep this description")
        self.attached = None
        self.version_exists = True
        self.platform_history = [self.previous]
        patcher = patch.object(apple, "Client")
        client = patcher.start()
        self.addCleanup(patcher.stop)
        self.api = client.return_value
        self.api.get.side_effect = self.get
        self.api.list.side_effect = self.list
        self.api.create.side_effect = self.create
        self.api.update.side_effect = self.update

    def get(self, path, optional=False):
        if path == "/v1/apps/111":
            return self.app
        if path == "/v1/appStoreVersions/current":
            return self.version
        if path == "/v1/appStoreVersions/current/build":
            return self.attached
        raise AssertionError(path)

    def list(self, path, params=None):
        if path == "/v1/apps/111/appStoreVersions":
            versions = ([self.version] if self.version_exists else []) + self.platform_history
            return [r for r in versions if (params.get("filter[versionString]") is None
                    or r["attributes"]["versionString"] == params["filter[versionString]"])]
        if path == "/v1/preReleaseVersions":
            return [row("preReleaseVersions", "train")]
        if path == "/v1/preReleaseVersions/train/builds":
            return [self.build] if self.build else []
        if path == "/v1/appStoreVersions/current/appStoreVersionLocalizations":
            return [self.localized]
        if path == "/v1/apps/111/buildUploads":
            return []
        raise AssertionError(path)

    def create(self, path, kind, attributes=None, relationships=None):
        if path != "/v1/appStoreVersions":
            raise AssertionError(path)
        self.version_exists = True
        return self.version

    def update(self, path, record, attributes, relationships=None):
        if path == "/v1/appStoreVersionLocalizations":
            self.localized = {**record, "attributes": {**record["attributes"], **attributes}}
            return self.localized
        if path == "/v1/appStoreVersions":
            self.version = {**record, "attributes": {**record["attributes"], **attributes}}
            if relationships:
                self.assertEqual(relationships, {"build": ref("builds", self.build["id"])})
                self.attached = self.build
            return self.version
        raise AssertionError(path)

    def execute(self, credentials=None):
        return apple.execute("draft", self.manifest, self.root, credentials or {})

    def test_saves_and_verifies_exact_draft_without_submit(self):
        result = self.execute()
        self.assertEqual(result["status"], "draft")
        self.assertEqual(result["versionId"], "current")
        self.assertEqual(result["attachedBuildId"], "right-build")
        self.assertEqual(result["versionState"], "PREPARE_FOR_SUBMISSION")
        self.assertEqual(result["verifiedWhatsNewLocales"], ["en-US"])
        self.assertEqual(self.localized["attributes"]["description"], "Keep this description")
        self.assertEqual([call.args[0] for call in self.api.update.call_args_list],
                         ["/v1/appStoreVersionLocalizations", "/v1/appStoreVersions"])
        self.api.create.assert_not_called()
        self.api.update.reset_mock()
        self.assertEqual(self.execute()["status"], "draft")
        self.api.create.assert_not_called()
        self.api.update.assert_not_called()

    def test_creates_first_version_without_writing_unsupported_notes(self):
        self.version_exists = False
        self.platform_history = []
        result = self.execute()
        self.assertEqual(result["status"], "draft")
        self.assertEqual(result["skippedWhatsNewLocales"], ["en-US"])
        self.api.create.assert_called_once_with("/v1/appStoreVersions", "appStoreVersions", {
            "platform": "IOS", "versionString": "1.1", "releaseType": "MANUAL",
        }, {"app": ref("apps", "111")})
        self.assertEqual(self.localized["attributes"]["whatsNew"], "Old text")

    def test_does_not_change_submitted_version_or_replace_an_unrelated_attachment(self):
        self.version["attributes"]["appVersionState"] = "WAITING_FOR_REVIEW"
        with self.assertRaisesRegex(ValueError, "WAITING_FOR_REVIEW"):
            self.execute()
        self.version["attributes"]["appVersionState"] = "PREPARE_FOR_SUBMISSION"
        self.attached = row("builds", "other-build", version="22", processingState="VALID")
        with self.assertRaisesRegex(ValueError, "different build"):
            self.execute()
        self.api.create.assert_not_called()
        self.api.update.assert_not_called()

    def test_existing_processing_build_is_reported_as_partial_without_duplicate_upload(self):
        self.build["attributes"]["processingState"] = "PROCESSING"
        with patch.object(apple, "upload") as send, patch("transporter.apple_release.time.sleep"):
            result = self.execute()
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["processingState"], "PROCESSING")
        self.assertEqual(result["versionId"], "current")
        self.assertIsNone(self.attached)
        send.assert_not_called()

    def test_delivers_a_matching_artifact_and_attaches_when_apple_finishes_processing(self):
        self.version_exists = False
        self.build = None
        cfg = self.manifest["platforms"]["apple"]
        cfg["artifact"] = "release.ipa"
        artifact = self.root / cfg["artifact"]
        key = self.root / "test-key.p8"
        key.touch()
        with ZipFile(artifact, "w") as package:
            package.writestr("Payload/Test.app/Info.plist", plistlib.dumps({
                "CFBundleIdentifier": cfg["bundleId"], "CFBundleShortVersionString": cfg["version"],
                "CFBundleVersion": cfg["buildNumber"], "CFBundleSupportedPlatforms": ["iPhoneOS"],
            }))

        def accepted(*args, **kwargs):
            self.build = row("builds", "from-upload", version="23", processingState="PROCESSING")
            return Mock(returncode=0)

        def processed(delay):
            self.build["attributes"]["processingState"] = "VALID"

        auth = {"issuerId": "test-issuer", "keyId": "TESTKEY", "keyPath": str(key)}
        with patch("transporter.apple_release.subprocess.run", side_effect=accepted) as send, \
             patch("transporter.apple_release.time.sleep", side_effect=processed) as wait:
            result = self.execute(auth)
        send.assert_called_once()
        self.assertIn(str(artifact), send.call_args.args[0])
        wait.assert_called_once_with(3)
        self.assertEqual(result["status"], "draft")
        self.assertEqual(result["attachedBuildId"], "from-upload")
