import json
import plistlib
import tempfile
import unittest
from pathlib import Path

from transporter.context import discover, scaffold


class ContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, path, data):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            file.write_bytes(data)
        else:
            file.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return file

    def test_imports_localized_catalog_and_preserves_order(self):
        self.write("Widget.xcodeproj/project.pbxproj", """
          PRODUCT_BUNDLE_IDENTIFIER = com.example.widget;
          MARKETING_VERSION = 2.1;
        """)
        self.write("app-store/metadata/listing.json", {"localizations": {"fr-FR": {"name": "Minuterie", "subtitle": "Par projet"}}})
        self.write("app-store/screenshots/manifest.json", {"displaySets": {"APP_IPHONE_67": {}}, "localizations": {"fr-FR": ["2.jpg", "1.jpg"]}})
        self.write("app-store/screenshots/APP_IPHONE_67/1.jpg", b"source")
        self.write("app-store/screenshots/APP_IPHONE_67/2.jpg", b"source")
        self.write("Widget.storekit", {"products": [{"productID": "extra", "type": "NonConsumable", "referenceName": "Extra"}]})
        self.write("app-store/metadata/purchases.json", {"products": [{"productId": "extra", "localizations": {"fr-FR": {"name": "Extra", "description": "Temps"}}}]})
        self.write("app-store/screenshots/iap-review/review.jpg", b"source")
        self.write("Widget/PrivacyInfo.xcprivacy", plistlib.dumps({"NSPrivacyTracking": False}))
        context = discover(self.root)
        manifest = scaffold(self.root, context)
        apple = manifest["platforms"]["apple"]
        self.assertEqual(apple["bundleId"], "com.example.widget")
        self.assertEqual(apple["version"], "2.1")
        self.assertEqual(apple["locales"]["fr-FR"]["name"], "Minuterie")
        self.assertEqual([Path(p).name for p in apple["locales"]["fr-FR"]["screenshots"]["APP_IPHONE_67"]], ["2.jpg", "1.jpg"])
        self.assertEqual([(p["productId"], p["type"]) for p in apple["purchases"]], [("extra", "NON_CONSUMABLE")])
        self.assertEqual(apple["purchases"][0]["locales"]["fr-FR"]["description"], "Temps")
        self.assertNotIn("google", manifest["platforms"])
        self.assertIn("Widget/PrivacyInfo.xcprivacy", json.dumps(context))

    def test_gradle_fastlane_and_flutter(self):
        self.write("pubspec.yaml", "name: tiny_timer\nversion: 1.2.4+18\ndependencies:\n  flutter:\n    sdk: flutter")
        self.write("android/app/build.gradle", """android { defaultConfig {
              applicationId 'com.example.timer'
              versionCode 18
              versionName '1.2.4'
            } }""")
        self.write("android/app/src/main/AndroidManifest.xml", '<manifest xmlns:android="http://schemas.android.com/apk/res/android"><uses-permission android:name="android.permission.CAMERA" /></manifest>')
        self.write("android/play-store/listing.json", {"defaultLanguage":"de-DE", "supportEmail":"private@example.invalid", "localizations":{"de-DE":{"name":"Uhr","fullDescription":"Planung"}}})
        self.write("fastlane/metadata/android/de-DE/short_description.txt", "Dein Plan")
        self.write("android/play-store/screenshots/01-main.png", b"source")
        self.write("android/play-store/graphics/app-icon.png", b"source")
        self.write(".env", "TOP_SECRET_KEY=DO_NOT_PRINT")
        self.write("build/demo/build.gradle", "applicationId 'com.wrong.demo'")
        self.write("README.md", "# Tiny Timer\n\n## Features\n\n- Countdown by project\n\n## Setup\n\n- export TOP_SECRET_KEY=DO_NOT_PRINT")
        context = discover(self.root)
        self.assertIn("flutter", json.dumps(context).lower())
        self.assertNotIn("DO_NOT_PRINT", json.dumps(context))
        self.assertNotIn("private@example.invalid", json.dumps(context))
        self.assertIn("android.permission.CAMERA", json.dumps(context))
        result = scaffold(self.root, context)
        google = result["platforms"]["google"]
        self.assertEqual(google["packageName"], "com.example.timer")
        self.assertEqual(google["versionCode"], 18)
        locale = google["locales"]["de-DE"]
        self.assertEqual((locale["title"], locale["shortDescription"]), ("Uhr", "Dein Plan"))
        self.assertEqual(locale["images"]["phoneScreenshots"], ["android/play-store/screenshots/01-main.png"])
        self.assertIn("Countdown by project", result["product"]["features"])
        self.assertNotIn("apple", result["platforms"])

    def test_multiple_apps_expose_ambiguity_and_skip_symlinks(self):
        self.write("one/build.gradle.kts",'android { defaultConfig { applicationId = "com.example.one" } }')
        self.write("two/build.gradle.kts",'android { defaultConfig { applicationId = "com.example.two" } }')
        self.write("private", "SECRET")
        (self.root / "Info.plist").symlink_to(self.root / "private")
        context = discover(self.root)
        self.assertFalse(scaffold(self.root, context)["platforms"]["google"]["packageName"])
        self.assertIn("com.example.two", json.dumps(context))
        self.assertNotIn("SECRET", json.dumps(context))

    def test_expo_catalog_and_private_notes(self):
        self.write("app.json", {"expo": {"name": "Clock", "version": "3.0",
                   "ios": {"bundleIdentifier": "com.example.clock"},
                   "android": {"package": "com.example.clock", "versionCode": 24},
                   "extra": {"private": "VALUE_TO_HIDE"}}})
        self.write("android/play-store/products.json", {"oneTimeProducts": [{
            "productId": "clock.gold", "regionsVersion": "2022/02",
            "purchaseOptions": [{"purchaseOptionId": "gold-buy", "state": "ACTIVE", "buyOption": {"legacyCompatible": True}}],
            "listings": [{"languageCode": "en-US", "title": "Gold", "description": "Extra dials"}]}]})
        self.write("android/app/build/outputs/bundle/release/app-release.aab", b"bundle")
        self.write("app-store/metadata/purchases.json", {"products": [{
            "productId": "gold", "type": "NON_CONSUMABLE", "referenceName": "Gold",
            "reviewNotes": "Private demo account VALUE_TO_HIDE",
            "baseTerritory": "USA", "priceUSD": "2.99"}]})
        self.write("app-store/bak.xcarchive/Products/Bogus.app/Info.plist",
                   plistlib.dumps({"CFBundleIdentifier": "com.wrong.archive"}))
        self.write("Broken/Info.plist", b'<?xml version="1.0"?><plist><dict>')
        ctx = discover(self.root)
        self.assertNotIn("VALUE_TO_HIDE", json.dumps(ctx))
        self.assertTrue(ctx["warnings"])
        result = scaffold(self.root, ctx)
        self.assertEqual(result["platforms"]["apple"]["bundleId"], "com.example.clock")
        self.assertEqual(result["platforms"]["apple"]["purchases"][0]["price"]["customerPrice"], "2.99")
        gp = result["platforms"]["google"]["purchases"][0]
        self.assertEqual(gp["type"], "oneTimeProduct")
        self.assertEqual(gp["listings"][0]["languageCode"], "en-US")
        self.assertEqual(gp["purchaseOptions"], [{"purchaseOptionId": "gold-buy", "buyOption": {"legacyCompatible": True}}])
        self.assertEqual(result["platforms"]["google"]["artifact"], "android/app/build/outputs/bundle/release/app-release.aab")
        self.assertNotIn("locales", gp)

    def test_xcode_application_target_excludes_test_bundles(self):
        app, configs, build, test = [f"{n:024X}" for n in range(1, 5)]
        self.write("Demo.xcodeproj/project.pbxproj", f"""
        {app} /* Demo */ = {{
             isa = PBXNativeTarget;
             buildConfigurationList = {configs} /* configs */;
             productType = "com.apple.product-type.application";
        }};
        {configs} /* configs */ = {{
             buildConfigurations = (
                 {build} /* Release */,
             );
        }};
        {build} /* Release */ = {{
             buildSettings = {{
                 PRODUCT_BUNDLE_IDENTIFIER = org.example.demo;
             }};
        }};
        {test} /* Release */ = {{
             buildSettings = {{
                 PRODUCT_BUNDLE_IDENTIFIER = org.example.demotests;
             }};
        }};
        """)
        self.assertEqual(scaffold(self.root, discover(self.root))["platforms"]["apple"]["bundleId"], "org.example.demo")
