import io
import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from zipfile import ZipFile

from transporter import apple
from transporter.apple_client import ApiError, Client, ref
from transporter.apple_media import Screenshots, digest
from transporter.apple_release import submit


def record(kind, identifier, **attrs):
    return {"type": kind, "id": identifier, "attributes": attrs}


def specification(**values):
    cfg = {"bundleId": "org.example.app", "appId": "111", "version": "1.0",
           "platform": "IOS", "locales": {}, "purchases": [], **values}
    return {"product": {"version": "1.0"}, "platforms": {"apple": cfg}}


class AppleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.app = record("apps", "111", bundleId="org.example.app", sku="TEST")
        self.version = record("appStoreVersions", "v", versionString="1.0", platform="IOS",
                              appVersionState="PREPARE_FOR_SUBMISSION", releaseType="MANUAL")

    def execute(self, action, manifest):
        return apple.execute(action, manifest, self.root, {})

    def test_plan_offline(self):
        with patch.object(apple, "Client", side_effect=AssertionError("online")):
            result = self.execute("plan", specification(locales={"fr-FR": {"name": "Essai"}}))
        self.assertEqual(result["status"], "planned")
        self.assertIn("fr-FR", str(result))

    def test_app_binding(self):
        with patch.object(apple, "Client") as factory:
            factory.return_value.get.return_value = record("apps", "111", bundleId="other.app")
            with self.assertRaisesRegex(ValueError, "bundleId"):
                self.execute("connect", specification())
            factory.return_value.create.assert_not_called()

    def test_apply_writes_only_requested_changed_locale_fields(self):
        cfg = specification(locales={"en-US": {"description": "Hello", "name": "Name"},
                                    "de-DE": {"description": "Hallo"}})
        version_locales = [record("appStoreVersionLocalizations", "en", locale="en-US", description="Old")]
        info_locales = [record("appInfoLocalizations", "ien", locale="en-US", name="Name")]
        values = {
            "/v1/apps/111/appStoreVersions": [self.version],
            "/v1/apps/111/appInfos": [record("appInfos", "info", state="PREPARE_FOR_SUBMISSION")],
            "/v1/appInfos/info/appInfoLocalizations": info_locales,
            "/v1/appStoreVersions/v/appStoreVersionLocalizations": version_locales,
        }
        with patch.object(apple, "Client") as factory:
            api = factory.return_value
            api.get.return_value = self.app
            api.list.side_effect = lambda path, params=None: values[path]
            api.create.return_value = record("appStoreVersionLocalizations", "de", locale="de-DE")
            result = self.execute("apply", cfg)
        self.assertEqual(result["status"], "applied")
        api.update.assert_called_once_with("/v1/appStoreVersionLocalizations", version_locales[0],
                                           {"description": "Hello"})
        api.create.assert_called_once_with("/v1/appStoreVersionLocalizations", "appStoreVersionLocalizations",
                                           {"locale": "de-DE", "description": "Hallo"},
                                           {"appStoreVersion": ref("appStoreVersions", "v")})

    def test_verify_missing_version_never_writes(self):
        with patch.object(apple, "Client") as factory:
            api = factory.return_value
            api.get.return_value = self.app
            api.list.return_value = []
            result = self.execute("verify", specification())
            self.assertEqual(result["status"], "partial")
            self.assertTrue(result["gaps"])
            api.create.assert_not_called()
            api.update.assert_not_called()

    def test_readiness_checks_attached_build_availability_contact_and_exact_submission(self):
        build = record("builds", "build", version="1", processingState="VALID")
        territory = record("territoryAvailabilities", "region", available=True)
        territory["relationships"] = {"territory": ref("territories", "USA")}
        review = record("reviewSubmissions", "exact", state="READY_FOR_REVIEW")
        version_item = record("reviewSubmissionItems", "item")
        version_item["relationships"] = {"appStoreVersion": ref("appStoreVersions", "v")}
        other_review = record("reviewSubmissions", "other", state="IN_REVIEW")
        other_review["relationships"] = {"appStoreVersionForReview": ref("appStoreVersions", "other-version")}
        singles = {"/v1/apps/111": self.app, "/v1/appStoreVersions/v/build": build,
                   "/v1/apps/111/appAvailabilityV2": record("appAvailabilities", "availability"),
                   "/v1/appStoreVersions/v/appStoreReviewDetail": record(
                       "appStoreReviewDetails", "details", contactFirstName="secret first", contactLastName="secret last",
                       contactEmail="secret@example.org", contactPhone="secret phone", demoAccountRequired=False)}
        lists = {"/v1/apps/111/appStoreVersions": [self.version],
                 "/v1/preReleaseVersions": [record("preReleaseVersions", "train")],
                 "/v1/preReleaseVersions/train/builds": [build],
                 "/v2/appAvailabilities/availability/territoryAvailabilities": [territory],
                 "/v1/apps/111/reviewSubmissions": [other_review, review],
                 "/v1/reviewSubmissions/exact/items": [version_item]}
        with patch.object(apple, "Client") as factory:
            api = factory.return_value
            api.list.side_effect = lambda path, params=None: lists[path]
            api.get.side_effect = lambda path, optional=False: singles[path]
            result = self.execute("readiness", specification(buildNumber="1"))
            lists["/v1/appStoreVersions/v/appStoreVersionLocalizations"] = []
            without_screenshot = self.execute("readiness", specification(buildNumber="1", locales={
                "en-US": {"screenshots": {"APP_IPHONE_67": ["not-present.png"]}}}))
            api.create.assert_not_called()
            api.update.assert_not_called()
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["gaps"], [])
        self.assertEqual(result["attachedBuildId"], "build")
        self.assertEqual(result["releaseType"], "MANUAL")
        self.assertEqual(result["availableTerritoryCount"], 1)
        self.assertEqual(result["reviewSubmission"], {"id": "exact", "state": "READY_FOR_REVIEW",
                                                       "versionItemId": "item", "purchaseVersionIds": [],
                                                       "itemsMatch": True})
        self.assertEqual([item["check"] for item in result["unconfirmed"]], ["appPrivacy"])
        self.assertTrue(result["consoleLinks"]["appPrivacy"].endswith("/apps/111/distribution/privacy"))
        self.assertNotIn("secret", str(result))
        self.assertEqual(without_screenshot["reviewSubmission"], result["reviewSubmission"])
        self.assertIn("not-present.png", str(without_screenshot["localMediaIssues"]))
        self.assertEqual([item["check"] for item in without_screenshot["unconfirmed"]], ["appPrivacy", "localMedia"])

    def test_apple_errors_keep_only_safe_codes_and_explain_app_privacy(self):
        response = {"errors": [{"code": "STATE_ERROR.ENTITY_STATE_INVALID", "detail": "private detail",
                                "meta": {"associatedErrors": {"/v1/appDataUsages/private": [
                                    {"code": "STATE_ERROR.APP_DATA_USAGES_REQUIRED", "title": "private title"},
                                    {"code": "invalid private value"}]}}}]}
        client = Client({"keyId": "key", "issuerId": "issuer", "keyPath": "unused"})
        client.bearer = Mock(return_value="secret bearer")
        client.opener.open = Mock(side_effect=HTTPError("https://example.com", 409, "conflict", None,
                                                       io.BytesIO(json.dumps(response).encode())))
        with self.assertRaises(ApiError) as raised:
            client.request("GET", "/v1/apps")
        error = raised.exception
        self.assertEqual(error.code, "STATE_ERROR.ENTITY_STATE_INVALID")
        self.assertEqual(error.associated_codes, ("STATE_ERROR.APP_DATA_USAGES_REQUIRED",))
        self.assertIn("App Privacy", str(error))
        self.assertIn("publish", str(error))
        self.assertNotIn("private", str(error))
        self.assertNotIn("secret", str(error))

    def test_readiness_distinguishes_known_gaps_from_denied_access(self):
        version = record("appStoreVersions", "v", versionString="1.0", platform="IOS",
                         appVersionState="PREPARE_FOR_SUBMISSION", releaseType="AFTER_APPROVAL")
        with patch.object(apple, "Client") as factory:
            api = factory.return_value
            api.list.side_effect = lambda path, params=None: [version] if path.endswith("/appStoreVersions") else []

            def read(path, optional=False):
                if path == "/v1/apps/111":
                    return self.app
                if path.endswith("/appAvailabilityV2"):
                    raise ApiError(403, "FORBIDDEN")
                if path.endswith("/appStoreReviewDetail"):
                    return record("appStoreReviewDetails", "details", demoAccountRequired=True, demoAccountName="private")
                return None

            api.get.side_effect = read
            result = self.execute("readiness", specification())
            api.create.assert_not_called()
            api.update.assert_not_called()
        self.assertIn("apple.buildNumber", str(result["gaps"]))
        self.assertIn("Attach the exact uploaded build", str(result["gaps"]))
        self.assertIn("contactFirstName", str(result["gaps"]))
        self.assertIn("demoAccountPassword", str(result["gaps"]))
        self.assertNotIn("demoAccountName", str(result["gaps"]))
        self.assertNotIn("private", str(result))
        self.assertIn("manual release", str(result["gaps"]))
        self.assertEqual([item["check"] for item in result["unconfirmed"]], ["appPrivacy", "availability"])

    def test_wrong_signed_package_rejected_before_delivery(self):
        ipa = self.root / "archive.ipa"
        with ZipFile(ipa, "w") as archive:
            archive.writestr("Payload/Test.app/Info.plist", plistlib.dumps({
                "CFBundleIdentifier": "different", "CFBundleVersion": "1",
                "CFBundleShortVersionString": "1.0", "CFBundleSupportedPlatforms": ["iPhoneOS"]}))
        with patch.object(apple, "Client") as factory, patch("subprocess.run") as runner:
            factory.return_value.get.return_value = self.app
            with self.assertRaisesRegex(ValueError, "CFBundleIdentifier"):
                self.execute("upload", specification(artifact="archive.ipa", buildNumber="1"))
        runner.assert_not_called()


    def test_unsupported_or_incomplete_purchase_blocks_before_writing(self):
        for p in [{"productId": "monthly", "type": "AUTO_RENEWABLE_SUBSCRIPTION"},
                  {"productId": "one", "type": "NON_CONSUMABLE"}]:
            with self.subTest(p=p), patch.object(apple, "Client") as factory:
                api = factory.return_value
                api.get.return_value = self.app
                result = self.execute("apply", specification(purchases=[p]))
                self.assertEqual(result["status"], "blocked")
                api.list.assert_not_called()
                api.create.assert_not_called()
                api.update.assert_not_called()

    def test_review_image_transfer_commit_and_resume(self):
        image = self.root / "review.png"
        image.write_bytes(b"mock image binary")
        checksum = digest(image, "md5")
        pending = record("inAppPurchaseAppStoreReviewScreenshots", "shot",
                         assetDeliveryState={"state": "AWAITING_UPLOAD"}, uploadOperations=[{"offset": 0}])
        complete = record("inAppPurchaseAppStoreReviewScreenshots", "shot",
                          assetDeliveryState={"state": "COMPLETE"}, sourceFileChecksum=checksum)
        api = Mock()
        api.get.side_effect = [None, complete, complete]
        api.create.return_value = pending
        api.update.return_value = pending
        media = Screenshots(api, self.root, "111", True, [])
        product = record("inAppPurchases", "iap")
        media.review(product, "review.png")
        media.review(product, "review.png")
        api.create.assert_called_once_with("/v1/inAppPurchaseAppStoreReviewScreenshots",
                                          "inAppPurchaseAppStoreReviewScreenshots",
                                          {"fileName": "review.png", "fileSize": image.stat().st_size},
                                          {"inAppPurchaseV2": ref("inAppPurchases", "iap")})
        api.transfer.assert_called_once_with(image, [{"offset": 0}])
        api.update.assert_called_once_with("/v1/inAppPurchaseAppStoreReviewScreenshots", pending,
                                           {"uploaded": True, "sourceFileChecksum": checksum})
        self.assertEqual(media.gaps, [])

    def test_retries_do_not_overwrite_existing_review_image(self):
        (self.root / "review.png").write_bytes(b"a")
        api = Mock()
        api.get.return_value = record("inAppPurchaseAppStoreReviewScreenshots", "s",
                                      assetDeliveryState={"state": "COMPLETE"}, sourceFileChecksum="different")
        media = Screenshots(api, self.root, "111", True, [])
        media.review(record("inAppPurchases", "iap"), "review.png")
        self.assertTrue(media.gaps)
        api.create.assert_not_called()
        api.transfer.assert_not_called()

    def test_verification_reports_extra_placements_and_order(self):
        media = Screenshots(Mock(), self.root, "111", False, [])
        media.order(["one"], ["outside", "one"], "MAC_PROFILE")
        self.assertIn("Apple has 2", media.gaps[0])
        self.assertIn("Actual order: outside, one", media.gaps[0])
        media.api.update.assert_not_called()

    def test_invalid_apple_image_blocks_all_draft_writes(self):
        (self.root / "bad.png").write_bytes(b"invalid file")
        listing = {"en-US": {"screenshots": {"MAC_PROFILE": ["bad.png"]}}}
        with patch.object(apple, "Client") as factory:
            api = factory.return_value
            api.get.return_value = self.app
            result = self.execute("apply", specification(locales=listing))
            self.assertEqual(result["status"], "blocked")
            api.list.assert_not_called()
            api.create.assert_not_called()
            api.update.assert_not_called()

    def test_asset_library_upload_then_place_and_preserve_unmanaged(self):
        file = self.root / "image.png"
        file.write_bytes(b"a")
        group = "IPHONE_DYNAMIC_ISLAND_LARGE_PROFILE"
        api = Mock()
        pending = record("appAssetLibraryImages", "image", state="AWAITING_UPLOAD", uploadOperations=["parts"])
        ready = record("appAssetLibraryImages", "image", state="PREPARE_FOR_SUBMISSION")
        placed = record("appAssetLibraryPlacements", "placed", state="PARENT_PREPARE_FOR_SUBMISSION")
        unmanaged = record("appAssetLibraryPlacements", "outside")
        api.list.side_effect = [[unmanaged], [], [unmanaged, placed]]
        api.get.side_effect = [record("appAssetLibraries", "library"), pending, ready]
        api.create.side_effect = [pending, placed, record("appAssetLibraryPlacementOrderingRequests", "order")]
        media = Screenshots(api, self.root, "111", True, [])
        media.sync(record("appStoreVersionLocalizations", "loc"), {group: ["image.png"]})
        api.transfer.assert_called_once_with(file, ["parts"])
        api.update.assert_called_once_with("/v1/appAssetLibraryImages", pending, {"uploaded": True})
        order = api.create.call_args_list[-1].args[3]["orderedPlacements"]["data"]
        self.assertEqual([entry["id"] for entry in order], ["placed", "outside"])
        self.assertEqual(media.gaps, [])

    def test_submit_checks_full_contents_and_manual_release_before_sending(self):
        api = Mock()
        build = record("builds", "exact")
        confirmed = dict(self.version)
        version = record("appStoreVersions", "v", releaseType="AFTER_APPROVAL")
        draft = record("reviewSubmissions", "draft", state="READY_FOR_REVIEW")
        item = record("reviewSubmissionItems", "i")
        item["relationships"] = {"appStoreVersion": ref("appStoreVersions", "v")}
        api.get.side_effect = [None, confirmed, build]
        api.list.side_effect = [[], [item]]
        api.create.side_effect = [draft, item]
        api.update.side_effect = [confirmed, record("reviewSubmissions", "draft", state="WAITING_FOR_REVIEW")]
        result = submit(api, self.app, {"platform": "IOS"}, version, build, [])
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(result["releaseType"], "MANUAL")
        self.assertEqual(api.update.call_args_list[0].args, ("/v1/appStoreVersions", version,
                         {"releaseType": "MANUAL"}, {"build": ref("builds", "exact")}))
        self.assertEqual(api.update.call_args_list[-1].args, ("/v1/reviewSubmissions", draft, {"submitted": True}))

    def test_refuses_to_submit_unrelated_or_unconfirmed_items(self):
        api = Mock()
        api.list.side_effect = [[record("reviewSubmissions", "draft")], [record("reviewSubmissionItems", "other")]]
        with self.assertRaisesRegex(ValueError, "other review items"):
            submit(api, self.app, {"platform": "IOS"}, self.version, record("builds", "exact"), [])
        api.create.assert_not_called()
        api.update.assert_not_called()


    def test_purchase_v2_and_first_purchase_manual_submission(self):
        spec = specification(purchases=[{"productId": "one", "referenceName": "One", "type": "NON_CONSUMABLE",
                                         "locales": {"en-US": {"name": "One", "description": "One use"}}}],
                             buildNumber="1")
        product = record("inAppPurchases", "iap", productId="one", name="One", inAppPurchaseType="NON_CONSUMABLE",
                         state="READY_TO_SUBMIT")
        iap_version = record("inAppPurchaseVersions", "iv", state="PREPARE_FOR_SUBMISSION")
        localization = record("inAppPurchaseLocalizations", "loc", locale="en-US", name="One", description="One use")
        build = record("builds", "build", version="1", processingState="VALID")
        rows = {
            "/v1/apps/111/appStoreVersions": [self.version],
            "/v1/apps/111/inAppPurchasesV2": [product, record("inAppPurchases", "approved-consumable",
                                                            inAppPurchaseType="CONSUMABLE", state="APPROVED")],
            "/v2/inAppPurchases/iap/versions": [iap_version], "/v1/inAppPurchaseVersions/iv/localizations": [localization],
            "/v1/inAppPurchaseAvailabilities/avail/availableTerritories": [record("territories", "USA")],
            "/v1/preReleaseVersions": [record("preReleaseVersions", "train")],
            "/v1/preReleaseVersions/train/builds": [build],
        }
        singles = {
            "/v1/apps/111": self.app,
            "/v2/inAppPurchases/iap/appStoreReviewScreenshot": record("inAppPurchaseAppStoreReviewScreenshots", "rs",
                                                                    assetDeliveryState={"state": "COMPLETE"}),
            "/v2/inAppPurchases/iap/inAppPurchaseAvailability": record("inAppPurchaseAvailabilities", "avail"),
            "/v2/inAppPurchases/iap/iapPriceSchedule": record("inAppPurchasePriceSchedules", "price"),
        }
        with patch.object(apple, "Client") as factory:
            api = factory.return_value
            api.list.side_effect = lambda path, params=None: rows[path]
            api.get.side_effect = lambda path, optional=False: singles[path]
            result = self.execute("submit", spec)
            self.assertEqual(result["status"], "blocked")
            self.assertIn("First IAP", str(result["gaps"]))
            self.assertEqual(result["firstPurchaseTypes"], ["NON_CONSUMABLE"])
            self.assertIn("Monetization", result["reviewPath"])
            api.create.assert_not_called()
            api.update.assert_not_called()

            rows["/v1/apps/111/inAppPurchasesV2"][1]["attributes"]["inAppPurchaseType"] = "NON_CONSUMABLE"
            with patch.object(apple, "submit", return_value={"status": "submitted"}) as submit_mock:
                result = self.execute("submit", spec)
            self.assertEqual(result["status"], "submitted")
            self.assertEqual(submit_mock.call_args.args[-1], ["iv"])

    def test_app_categories_and_commercial_readback(self):
        cfg = specification(primaryCategory="PRODUCTIVITY", price={"baseTerritory": "USA", "customerPrice": "0"},
                            availability={"territories": ["USA"], "availableInNewTerritories": False})
        avail = record("territoryAvailabilities", "region", available=True)
        avail["relationships"] = {"territory": ref("territories", "USA")}
        price = record("appPrices", "price")
        price["relationships"] = {"appPricePoint": ref("appPricePoints", "free")}
        singles = {
            "/v1/apps/111": self.app, "/v1/apps/111/appAvailabilityV2": record("appAvailabilities", "avail", availableInNewTerritories=False),
            "/v1/apps/111/appPriceSchedule": record("appPriceSchedules", "prices"),
            "/v1/appPriceSchedules/prices/baseTerritory": record("territories", "USA"),
            "/v3/appPricePoints/free": record("appPricePoints", "free", customerPrice="0.00"),
            "/v1/appInfos/info/primaryCategory": record("appCategories", "PRODUCTIVITY"),
        }
        rows = {"/v1/apps/111/appStoreVersions": [self.version],
                "/v1/apps/111/appInfos": [record("appInfos", "info", state="PREPARE_FOR_SUBMISSION")],
                "/v2/appAvailabilities/avail/territoryAvailabilities": [avail],
                "/v1/appPriceSchedules/prices/manualPrices": [price]}
        with patch.object(apple, "Client") as factory:
            api = factory.return_value
            api.get.side_effect = lambda path, optional=False: singles[path]
            api.list.side_effect = lambda path, params=None: rows[path]
            result = self.execute("verify", cfg)
            self.assertEqual(result["status"], "verified")
            api.create.assert_not_called()
            api.update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
