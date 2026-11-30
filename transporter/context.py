"""Read-only discovery of app identity, store copy, purchase catalogs and media.

Project files are parsed as data. Nothing in a project is imported or executed.
Discovery uses project-relative evidence paths, including when more than one
target or variant makes a value ambiguous.
"""
from __future__ import annotations

import copy
import json
import os
import plistlib
import re
import xml.etree.ElementTree as ET
from xml.parsers.expat import ExpatError
from pathlib import Path

from .assets import APPLE_SIZES, inspect_asset

SKIP_DIRS = {"build", "Build", "dist", "DerivedData", "Pods", "node_modules", "Carthage",
             "vendor", "venv", "target", "coverage", "xcuserdata", "__pycache__", "out"}
APPLE_FIELDS = ("name", "subtitle", "description", "keywords", "promotionalText",
                "supportUrl", "privacyUrl", "marketingUrl", "whatsNew")
PLAY_FIELDS = ("title", "shortDescription", "fullDescription", "video")
LOCALE = re.compile(r"[a-z]{2,3}(?:-(?:[A-Z][a-z]{3}|[A-Z]{2}|[0-9]{3}))*$")
APP_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)+$")
PRODUCT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,149}$")
SDK_MARKERS = {
    "analytics": r"FirebaseAnalytics|firebase[-_/]analytics|com\.amplitude|mixpanel",
    "crash reporting": r"Crashlytics|io\.sentry|sentry_flutter|@sentry/",
    "ads": r"GoogleMobileAds|play-services-ads\b|google_mobile_ads",
    "purchases": r"\bStoreKit\b|billingclient|in_app_purchase|react-native-iap|RevenueCat",
    "location": r"CoreLocation|play-services-location|geolocator",
    "tracking authorization": r"AppTrackingTransparency|ATTrackingManager",
}
FASTLANE_FIELDS = {
    "title": "title", "name": "name", "subtitle": "subtitle", "description": "description",
    "keywords": "keywords", "promotional_text": "promotionalText", "support_url": "supportUrl",
    "marketing_url": "marketingUrl", "privacy_url": "privacyUrl", "release_notes": "whatsNew",
    "short_description": "shortDescription", "full_description": "fullDescription",
    "short-description": "shortDescription", "full-description": "fullDescription", "video": "video",
}
APPLE_TYPES = {
    "Consumable": "CONSUMABLE", "NonConsumable": "NON_CONSUMABLE",
    "NonRenewingSubscription": "NON_RENEWING_SUBSCRIPTION",
    "RecurringSubscription": "AUTO_RENEWABLE_SUBSCRIPTION",
    "AutoRenewableSubscription": "AUTO_RENEWABLE_SUBSCRIPTION",
}
SECRET = re.compile(r"-----BEGIN [\w ]*PRIVATE KEY|\b(?:pass(?:word|phrase)|(?:api|private|access)[ _-]?key|access[ _-]?token|secret)\s*[:=]|https?://[^\s/]+@|https?://\S*[?&](?:signature|token|key)=", re.I)


def _clean(value):
    if not isinstance(value, str) or SECRET.search(value) or "\x00" in value:
        return ""
    return value.strip()


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _read(file):
    if file.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("File exceeds the discovery size limit")
    return file.read_bytes()


def _files(root):
    for folder, dirs, files in os.walk(root, followlinks=False):
        # Bundle task outputs live inside an otherwise generated Gradle tree.
        # Inspect only its established output layout, including Flutter bundles.
        if "build" in dirs:
            for relative in ("build/outputs/bundle", "build/app/outputs/bundle"):
                output = Path(folder, relative)
                if any(p.is_symlink() for p in (output, *output.parents) if p.is_relative_to(folder)):
                    continue
                if output.is_dir():
                    for variant in sorted(output.iterdir()):
                        if variant.is_symlink() or not variant.is_dir():
                            continue
                        yield from (p for p in sorted(variant.glob("*.aab")) if not p.is_symlink() and p.is_file())
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS
                         and not d.endswith((".app", ".xcarchive", ".dSYM", ".framework", ".xcframework", ".bundle"))
                         and not (Path(folder) / d).is_symlink())
        for name in sorted(files):
            file = Path(folder, name)
            if not name.startswith(".") and not file.is_symlink() and file.is_file():
                yield file


def _locale(value):
    return value if isinstance(value, str) and LOCALE.fullmatch(value) else None


def _platform(path):
    parts = set(path.lower().split("/"))
    if parts.intersection({"play-store", "play_store", "google-play", "google_play"}):
        return "google"
    if parts.intersection({"app-store", "app_store", "apple-store"}):
        return "apple"
    if "fastlane" in parts:
        return "google" if "android" in parts and "/metadata/android/" in "/" + path.lower() else "apple"
    if "play" in parts and "src" in parts:
        return "google"
    return None


def _store_locale(rec, locale):
    return rec["locales"].setdefault(locale, {})


def _candidate(ctx, field, value, path, pattern=None):
    if value is None or value == "" or (pattern and not pattern.fullmatch(str(value))):
        return
    entry = {"value": value, "source": path}
    if entry not in ctx["candidates"].setdefault(field, []):
        ctx["candidates"][field].append(entry)


def _one(ctx, field):
    values = {row["value"] for row in ctx["candidates"].get(field, [])}
    return next(iter(values)) if len(values) == 1 else None


def _flag(ctx, platform, path):
    rec = ctx["platforms"].setdefault(platform, {"sources": [], "locales": {}, "purchases": []})
    if path not in rec["sources"]:
        rec["sources"].append(path)
    return rec


def _feature_docs(ctx, text, path):
    section = False
    for line in text.splitlines():
        match = re.match(r"^#{1,6}\s+(.+)", line)
        if match:
            section = match[1].strip().lower() in {"features", "key features", "functionality", "возможности", "функции"}
            continue
        item = re.match(r"^\s*[-*+]\s+(.+)$", line)
        if section and item:
            feature = _clean(item[1])
            if feature and len(feature) <= 300 and not any(t in feature for t in ("[", "`", "<", "@")):
                _candidate(ctx, "feature", feature, path)


def _sdk_hints(ctx, text, path):
    for name, marker in SDK_MARKERS.items():
        if re.search(marker, text, re.I):
            ctx["privacyEvidence"].append({"source": path, "indicator": name})


def _native_project(ctx, text, path):
    _flag(ctx, "apple", path)
    # Xcode records test bundles, widgets and extensions next to the application.
    # Follow the app target's configuration references before reading those settings.
    target_text = text
    if path.endswith("project.pbxproj"):
        entry = r"(?ms)^([ \t]*)([a-fA-F0-9]{24})(?: /\*[^\n]*?\*/)? = \{[ \t]*\n(.*?)^\1\};"
        objects = {match[2]: match[3] for match in re.finditer(entry, text)}
        lists = [m[1] for body in objects.values() if 'productType = "com.apple.product-type.application";' in body
                 and (m := re.search(r"buildConfigurationList = (\w+)", body))]
        builds = [key for config in lists if config in objects
                  for group in re.findall(r"buildConfigurations = \((.*?)\)", objects[config], re.S)
                  for key in re.findall(r"(?:^|,)\s*(\w+)", group)]
        selected = [objects[key] for key in builds if key in objects]
        if selected:
            target_text = "\n".join(selected)
    for field, setting, pattern in [
        ("bundleId", "PRODUCT_BUNDLE_IDENTIFIER", APP_ID),
        ("appleVersion", "MARKETING_VERSION", re.compile(r"\d+(?:\.\d+){0,2}")),
        ("productName", "INFOPLIST_KEY_CFBundleDisplayName", None),
        ("appleSDK", "SDKROOT", re.compile(r"iphoneos|macosx|appletvos|xros")),
    ]:
        settings = target_text
        if setting == "SDKROOT" and setting not in target_text:
            settings = text
        for raw in re.findall(r"\b" + setting + r"\s*=\s*([^;\n]+)", settings):
            value = _clean(raw.strip().strip('"'))
            if value and "$" not in value:
                _candidate(ctx, field, value, path, pattern)


def _android_build(ctx, text, path):
    if not re.search(r"com\.android\.application|applicationId\s*(?:=|['\"])|libs\.plugins\.android\.application", text):
        return
    _flag(ctx, "google", path)
    ctx["frameworks"].add("Gradle")
    for field, setting, pattern in [
        ("packageName", "applicationId", APP_ID),
        ("googleVersion", "versionName", re.compile(r"[^$\s'\"()]{1,60}")),
    ]:
        for value in re.findall(r"\b" + setting + r"\s*(?:=\s*)?['\"]([^'\"]+)['\"]", text):
            _candidate(ctx, field, value, path, pattern)
    for code in re.findall(r"\bversionCode\s*(?:=\s*)?([0-9]+)\b(?![.\w])", text):
        _candidate(ctx, "versionCode", int(code), path)
    # A suffix or computed identifier means defaultConfig alone cannot identify a release variant.
    if re.search(r"\bapplicationIdSuffix\b|\bapplicationId\s*=\s*(?!\s*['\"])[A-Za-z_$]", text):
        ctx["variantSources"].append(path)


def _xml(ctx, data, path, name):
    root = ET.fromstring(data)
    android = "{http://schemas.android.com/apk/res/android}"
    if name == "AndroidManifest.xml":
        if "src/test/" in path or "src/androidTest/" in path:
            return
        _flag(ctx, "google", path)
        if value := root.get("package"):
            _candidate(ctx, "manifestPackage", value, path, APP_ID)
        for node in root:
            if node.tag.startswith("uses-permission") and (value := node.get(android + "name")):
                if re.fullmatch(r"[A-Za-z][\w.]{0,180}", value):
                    ctx["privacyEvidence"].append({"source": path, "indicator": value})
        for node in root.findall("application"):
            value = _clean(node.get(android + "label"))
            if value and not value.startswith(("@", "$")):
                _candidate(ctx, "productName", value, path)
    elif name in {"locales_config.xml", "locale_config.xml"}:
        for node in root.findall("locale"):
            if tag := _locale(node.get(android + "name")):
                ctx["appLocales"].add(tag)
    elif name == "strings.xml" and "/values/" in "/" + path:
        for node in root.findall("string[@name='app_name']"):
            if value := _clean(node.text):
                _candidate(ctx, "productName", value, path)


def _plist(ctx, data, path, name):
    doc = _dict(plistlib.loads(data))
    if name.endswith(".xcprivacy"):
        ctx["privacyEvidence"].append({"source": path, "indicator": "privacy manifest",
                                      "trackingDeclaration": doc.get("NSPrivacyTracking") if isinstance(doc.get("NSPrivacyTracking"), bool) else None})
        for field in ("NSPrivacyAccessedAPITypes", "NSPrivacyCollectedDataTypes"):
            for row in _list(doc.get(field)):
                value = _dict(row).get(field[:-1])
                if isinstance(value, str) and re.fullmatch(r"NSPrivacy\w+", value):
                    ctx["privacyEvidence"].append({"source": path, "indicator": value})
    else:
        for key in doc:
            if key.startswith("NS") and key.endswith("UsageDescription"):
                ctx["privacyEvidence"].append({"source": path, "indicator": key})
        for key, field in (("CFBundleIdentifier", "bundleId"), ("CFBundleShortVersionString", "appleVersion"),
                           ("CFBundleDisplayName", "productName")):
            val = _clean(doc.get(key))
            if val and "$" not in val:
                _flag(ctx, "apple", path)
                _candidate(ctx, field, val, path, APP_ID if field == "bundleId" else None)
        for value in _list(doc.get("CFBundleLocalizations")):
            if _locale(value):
                ctx["appLocales"].add(value)


def _localized_fields(row, platform):
    row = _dict(row)
    result = {}
    for key in APPLE_FIELDS if platform == "apple" else PLAY_FIELDS:
        value = _clean(row.get(key) or (row.get("name") if key == "title" else None))
        if value:
            result[key] = value
    return result


def _purchase(rec, row, default_type, platform):
    row = _dict(row)
    pid = row.get("productId") or row.get("productID") or row.get("sku")
    if not isinstance(pid, str) or not PRODUCT_ID.fullmatch(pid):
        return
    products = rec["purchases"]
    product = next((p for p in products if p["productId"] == pid), None)
    if product is None:
        product = {"productId": pid, "type": None}
        products.append(product)
    kind = _clean(row.get("type")) or default_type
    if platform == "apple":
        kind = APPLE_TYPES.get(kind, kind)
        if kind in APPLE_TYPES.values():
            product["type"] = kind
        if name := _clean(row.get("referenceName")):
            product["referenceName"] = name
        price = _dict(row.get("price"))
        territory = _clean(price.get("baseTerritory") or row.get("baseTerritory"))
        amount = price.get("customerPrice")
        if amount is None and territory == "USA":
            amount = row.get("priceUSD")
        if re.fullmatch(r"[A-Z]{3}", territory) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", str(amount)):
            product["price"] = {"baseTerritory": territory, "customerPrice": str(amount)}
        # Review notes may contain demo account passwords.
        review = _clean(row.get("reviewScreenshot"))
        if review and not Path(review).is_absolute() and ".." not in Path(review).parts:
            product["reviewScreenshot"] = review
    elif kind in {"subscription", "oneTimeProduct"}:
        product["type"] = kind
        if version := _clean(row.get("regionsVersion")):
            product["regionsVersion"] = version
        options = "purchaseOptions" if kind == "oneTimeProduct" else "basePlans"
        if plans := _list(row.get(options)):
            clean_plans = [_play_plan(p) for p in plans]
            if all(clean_plans):
                product[options] = clean_plans
    localizations = row.get("localizations") or row.get("locales") or row.get("listings")
    if isinstance(localizations, list):
        rows = [(r.get("locale") or r.get("languageCode"), r) for r in localizations if isinstance(r, dict)]
    else:
        rows = _dict(localizations).items()
    for lang, localized in rows:
        if _locale(lang):
            fields = _dict(localized)
            title = "name" if platform == "apple" else "title"
            values = {title: _clean(fields.get(title) or fields.get("displayName") or fields.get("name")),
                      "description": _clean(fields.get("description"))}
            values = {k: v for k, v in values.items() if v}
            if platform == "apple":
                product.setdefault("locales", {}).setdefault(lang, {}).update(values)
            else:
                listings = product.setdefault("listings", [])
                listing = next((r for r in listings if r["languageCode"] == lang), None)
                if listing is None:
                    listing = {"languageCode": lang}
                    listings.append(listing)
                listing.update(values)
                benefits = [_clean(b) for b in _list(fields.get("benefits"))]
                if benefits and all(benefits):
                    listing["benefits"] = benefits


def _play_plan(plan):
    # Only import recognizable store configuration. Omit the complete option on an
    # unrecognized structure so a partially copied price policy never gets applied.
    allowed = {
        "purchaseOptionId", "basePlanId", "regionalPricingAndAvailabilityConfigs", "regionalConfigs",
        "regionCode", "availability", "price", "currencyCode", "units", "nanos", "offerTags", "tag",
        "buyOption", "rentOption", "legacyCompatible", "multiQuantityEnabled", "rentalPeriod",
        "expirationPeriod", "newRegionsConfig", "newRegionsAvailability", "usdPrice", "eurPrice",
        "autoRenewingBasePlanType", "prepaidBasePlanType", "installmentsBasePlanType",
        "billingPeriodDuration", "gracePeriodDuration", "accountHoldDuration", "resubscribeState",
        "prorationMode", "legacyCompatibleSubscriptionOfferId", "timeExtension", "newSubscriberAvailability",
        "otherRegionsConfig", "otherRegionsNewSubscriberAvailability", "committedPaymentsCount",
        "renewalType", "taxSettings", "taxTier",
    }

    def public(value):
        if isinstance(value, dict):
            return all(k in allowed and public(v) for k, v in value.items())
        if isinstance(value, list):
            return all(public(v) for v in value)
        if isinstance(value, str):
            return bool(re.fullmatch(r"[A-Za-z0-9._-]{1,180}", value))
        return isinstance(value, (int, bool))

    data = {k: v for k, v in _dict(plan).items() if k != "state"}
    return data if public(data) else None


def _catalog(ctx, doc, path, platform):
    rec = _flag(ctx, platform, path)
    for row in _list(doc.get("products")):
        _purchase(rec, row, None, platform)
    for row in _list(doc.get("oneTimeProducts")):
        _purchase(rec, row, "oneTimeProduct", platform)
    for row in _list(doc.get("nonRenewingSubscriptions")):
        _purchase(rec, row, "NON_RENEWING_SUBSCRIPTION", platform)
    for group in _list(doc.get("subscriptionGroups")):
        for row in _list(_dict(group).get("subscriptions")):
            _purchase(rec, row, "AUTO_RENEWABLE_SUBSCRIPTION", platform)
    for row in _list(doc.get("subscriptions")):
        _purchase(rec, row, "subscription", platform)


def _store_json(ctx, doc, path, name, platform):
    if name == "listing.json":
        rec = _flag(ctx, platform, path)
        for locale, data in _dict(doc.get("localizations") or doc.get("locales")).items():
            if _locale(locale):
                _store_locale(rec, locale).update(_localized_fields(data, platform))
        field = "primaryLocale" if platform == "apple" else "defaultLanguage"
        _candidate(ctx, field, _locale(doc.get(field) or doc.get("defaultLocale")), path)
        if platform == "google":
            _candidate(ctx, "packageName", _clean(doc.get("applicationId")), path, APP_ID)
    elif name == "manifest.json" and platform == "apple" and "/screenshots/" in "/" + path:
        groups = [g for g in _dict(doc.get("displaySets")) if re.fullmatch(r"[A-Z][A-Z0-9_]{1,100}", g)]
        for locale, names in _dict(doc.get("localizations")).items():
            if not _locale(locale):
                continue
            for group in groups:
                files = [str(Path(path).parent / group / n) for n in _list(names)
                         if isinstance(n, str) and Path(n).name == n and n.lower().endswith((".png", ".jpg", ".jpeg"))]
                ctx["screenshotOrders"].append({"locale": locale, "group": group, "paths": files})
    else:
        _catalog(ctx, doc, path, platform)


def _fastlane(ctx, data, path, file):
    platform = _platform(path)
    locale = _locale(file.parent.name)
    field = FASTLANE_FIELDS.get(file.stem)
    if locale and platform and field in (APPLE_FIELDS if platform == "apple" else PLAY_FIELDS):
        if value := _clean(data):
            _store_locale(_flag(ctx, platform, path), locale)[field] = value


def _image(ctx, path):
    parts = Path(path).parts
    lower = tuple(part.lower() for part in parts)
    platform = _platform(path)
    stem = Path(path).stem.lower()
    kind = None
    if "iap-review" in lower or "iap_review" in lower:
        kind, platform = "reviewScreenshot", "apple"
    elif "screenshots" in lower or any(part.endswith("Screenshots") for part in parts):
        kind = next((p for p in parts if p.endswith("Screenshots") or p in APPLE_SIZES or p.endswith("_PROFILE")), "screenshot")
    elif platform == "google" and stem in {"featuregraphic", "feature-graphic", "feature_graphic", "featuregraphic-landscape"}:
        kind = "featureGraphic"
    elif platform == "google" and stem in {"icon", "app-icon", "app_icon"}:
        kind = "icon"
    elif platform == "google" and stem in {"tvbanner", "tv-banner", "tv_banner"}:
        kind = "tvBanner"
    elif any(p.endswith(".appiconset") for p in lower):
        kind, platform = "appIcon", "apple"
    if not kind:
        return
    locale = next((_locale(p) for p in reversed(parts[:-1]) if _locale(p) and p not in {"src", "ios", "app", "res"}), None)
    ctx["assets"].append({"path": path, "platform": platform, "kind": kind, "locale": locale})


def _source(ctx, text, path):
    _sdk_hints(ctx, text, path)
    file = Path(path)
    if re.search(r"(?:Screen|View|Activity|Page)s?$", file.stem) and not re.search(r"(?:Tests?|UITests|__tests__)(?:/|\.)", path):
        ctx["screenSources"].append(path)
    for pid in re.findall(r"""(?:setProductId\(\s*|\bproductI[Dd]\s*[:=]\s*)["']([A-Za-z0-9._-]+)["']""", text):
        _candidate(ctx, "purchaseId", pid, path, PRODUCT_ID)


def _process(ctx, file, path):
    name, suffix = file.name, file.suffix.lower()
    platform = _platform(path)
    if suffix in {".png", ".jpg", ".jpeg"}:
        _image(ctx, path)
        return
    if suffix in {".ipa", ".aab"}:
        _candidate(ctx, "appleArtifact" if suffix == ".ipa" else "googleArtifact", path, path)
        return
    for part in Path(path).parts[:-1]:
        if part.endswith(".lproj") and _locale(part[:-6]):
            ctx["appLocales"].add(part[:-6])
        if (lang := re.fullmatch(r"values-([a-z]{2,3})(?:-r([A-Z]{2}|\d{3}))?", part)):
            ctx["appLocales"].add("-".join(v for v in lang.groups() if v))
        if part.startswith("values-b+") and _locale(part[8:].replace("+", "-")):
            ctx["appLocales"].add(part[8:].replace("+", "-"))
    if name == "project.pbxproj" or suffix == ".xcconfig":
        if name == "project.pbxproj":
            ctx["frameworks"].add("Xcode")
        _native_project(ctx, _read(file).decode("utf-8"), path)
    elif name in {"build.gradle", "build.gradle.kts"}:
        text = _read(file).decode("utf-8")
        _android_build(ctx, text, path)
        _sdk_hints(ctx, text, path)
    elif name == "Info.plist" or suffix == ".xcprivacy":
        _plist(ctx, _read(file), path, name)
    elif name in {"AndroidManifest.xml", "strings.xml", "locales_config.xml", "locale_config.xml"}:
        _xml(ctx, _read(file), path, name)
    elif suffix == ".storekit":
        _catalog(ctx, _dict(json.loads(_read(file))), path, "apple")
    elif suffix == ".xcstrings":
        doc = _dict(json.loads(_read(file)))
        if tag := _locale(doc.get("sourceLanguage")):
            ctx["appLocales"].add(tag)
        for row in _dict(doc.get("strings")).values():
            ctx["appLocales"].update(k for k in _dict(_dict(row).get("localizations")) if _locale(k))
    elif name.lower() in {"privacy.html", "privacy.md", "privacy-policy.html", "support.html"}:
        ctx["policyFiles"].append(path)
    elif platform and name in {"listing.json", "purchases.json", "products.json", "subscriptions.json", "manifest.json"}:
        _store_json(ctx, _dict(json.loads(_read(file))), path, name, platform)
    elif platform and suffix == ".txt" and file.stem in FASTLANE_FIELDS:
        _fastlane(ctx, _read(file).decode("utf-8-sig"), path, file)
    elif name == "Appfile" and "fastlane" in Path(path).parts:
        text = _read(file).decode("utf-8")
        for store, key, field in (("apple", "app_identifier", "bundleId"), ("google", "package_name", "packageName")):
            for value in re.findall(r"^\s*" + key + r"\s*\(?\s*['\"]([^'\"]+)['\"]", text, re.M):
                if APP_ID.fullmatch(value):
                    _flag(ctx, store, path)
                    _candidate(ctx, field, value, path)
    elif name == "pubspec.yaml":
        text = _read(file).decode("utf-8")
        if re.search(r"^\s+flutter:\s*(?:#.*)?$", text, re.M):
            ctx["frameworks"].add("Flutter")
            if m := re.search(r"""^version:\s*["']?([\d.]+)(?:\+(\d+))?["']?\s*(?:#.*)?$""", text, re.M):
                _candidate(ctx, "sharedVersion", m[1], path)
                if m[2]:
                    _candidate(ctx, "sharedBuild", int(m[2]), path)
        _sdk_hints(ctx, text, path)
    elif name == "package.json":
        doc = _dict(json.loads(_read(file)))
        deps = {**_dict(doc.get("dependencies")), **_dict(doc.get("devDependencies"))}
        if "react-native" in deps:
            ctx["frameworks"].add("React Native")
        if "expo" in deps:
            ctx["frameworks"].add("Expo")
        _sdk_hints(ctx, " ".join(deps), path)
    elif name == "app.json":
        doc = _dict(json.loads(_read(file)))
        expo = _dict(doc.get("expo"))
        if expo:
            ctx["frameworks"].add("Expo")
            _candidate(ctx, "productName", _clean(expo.get("name")), path)
            _candidate(ctx, "sharedVersion", _clean(expo.get("version")), path)
        for store, platform_key, id_key, field in (("apple", "ios", "bundleIdentifier", "bundleId"),
                                                  ("google", "android", "package", "packageName")):
            config = _dict(expo.get(platform_key))
            if APP_ID.fullmatch(str(config.get(id_key, ""))):
                _flag(ctx, store, path)
                _candidate(ctx, field, config[id_key], path)
            if store == "google" and isinstance(config.get("versionCode"), int):
                _candidate(ctx, "versionCode", config["versionCode"], path)
        if not expo and "name" in doc and "displayName" in doc:
            _candidate(ctx, "productName", _clean(doc["displayName"]), path)
    elif path.lower() == "readme.md":
        _feature_docs(ctx, _read(file).decode("utf-8-sig"), path)
        ctx["documentation"].append(path)
    elif suffix in {".swift", ".kt", ".java", ".dart", ".tsx", ".jsx", ".m"}:
        if not any(s in path.lower().split("/") for s in ("test", "tests", "androidtest", "commontest", "uitests")):
            _source(ctx, _read(file).decode("utf-8"), path)


def discover(project: Path) -> dict:
    root = Path(project).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Project must be a directory")
    ctx = {"frameworks": set(), "platforms": {}, "candidates": {}, "appLocales": set(),
           "privacyEvidence": [], "screenSources": [], "policyFiles": [], "documentation": [],
           "assets": [], "screenshotOrders": [], "variantSources": [], "warnings": []}
    for file in _files(root):
        path = file.relative_to(root).as_posix()
        try:
            _process(ctx, file, path)
        except (OSError, ValueError, ET.ParseError, ExpatError, plistlib.InvalidFileException, OverflowError):
            ctx["warnings"].append(f"Could not read {path}")
    for field in ("frameworks", "appLocales"):
        ctx[field] = sorted(ctx[field])
    return ctx


def _media(project, ctx, store, rec, default_locale):
    paths = {a["path"] for a in ctx["assets"]}
    for order in ctx["screenshotOrders"] if store == "apple" else ():
        found = [p for p in order["paths"] if p in paths]
        if found:
            loc = _store_locale(rec, order["locale"])
            loc.setdefault("screenshots", {})[order["group"]] = found
    for asset in ctx["assets"]:
        if asset["platform"] != store:
            continue
        group = asset["kind"]
        locale = asset["locale"]
        path = asset["path"]
        if store == "google":
            if group == "screenshot":
                group = "phoneScreenshots"
            locale = locale or default_locale
            if locale:
                _store_locale(rec, locale).setdefault("images", {}).setdefault(group, []).append(path)
        elif locale and group not in {"reviewScreenshot", "appIcon"}:
            if group == "screenshot":
                try:
                    info = inspect_asset(Path(project) / path)
                except (ValueError, OSError):
                    continue
                dims = tuple(sorted([info["width"], info["height"]]))
                groups = [key for key, sizes in APPLE_SIZES.items() if dims in sizes]
                if len(groups) != 1:
                    continue
                group = groups[0]
            screenshots = _store_locale(rec, locale).setdefault("screenshots", {})
            files = screenshots.setdefault(group, [])
            if path not in files:
                files.append(path)


def scaffold(project: Path, discovery: dict) -> dict:
    ctx = discovery
    result = {}
    for store, imported in ctx["platforms"].items():
        apple = store == "apple"
        locales = copy.deepcopy(imported["locales"])
        default = _one(ctx, "primaryLocale" if apple else "defaultLanguage")
        if not default and len(locales) == 1:
            default = next(iter(locales))
        if default:
            locales.setdefault(default, {})
        if apple:
            rec = {"bundleId": _one(ctx, "bundleId"), "appId": None, "sku": None,
                   "version": _one(ctx, "appleVersion") or _one(ctx, "sharedVersion"),
                   "primaryLocale": default,
                   "platform": {"macosx": "MAC_OS", "appletvos": "TV_OS", "xros": "VISION_OS"}.get(_one(ctx, "appleSDK"), "IOS")}
        else:
            rec = {"packageName": _one(ctx, "packageName") if not ctx["variantSources"] else None,
                   "versionCode": _one(ctx, "versionCode") or _one(ctx, "sharedBuild"), "defaultLocale": default}
            if "packageName" not in ctx["candidates"] and not ctx["variantSources"]:
                rec["packageName"] = _one(ctx, "manifestPackage")
        rec.update({"locales": locales, "purchases": copy.deepcopy(imported["purchases"]),
                    "artifact": _one(ctx, store + "Artifact")})
        if rec["artifact"] and "debug" in re.split(r"[-./_]", rec["artifact"].lower()):
            rec["artifact"] = None
        _media(project, ctx, store, rec, default)
        for row in locales.values():
            row.setdefault("screenshots" if apple else "images", {})
        result[store] = rec
    default = _one(ctx, "defaultLanguage") or _one(ctx, "primaryLocale")
    if not default:
        defaults = {v for rec in result.values() for v in [rec.get("defaultLocale") or rec.get("primaryLocale")] if v}
        if len(defaults) == 1:
            default = defaults.pop()
    name = _one(ctx, "productName")
    if not name and default:
        names = {l.get("name") or l.get("title") for s in result.values() for k, l in s["locales"].items() if k == default}
        names.discard(None)
        if len(names) == 1:
            name = names.pop()
    versions = {v for field in ("appleVersion", "googleVersion", "sharedVersion") if (v := _one(ctx, field))}
    product = {"name": name, "version": next(iter(versions)) if len(versions) == 1 else None,
               "defaultLocale": default, "audience": None,
               "features": list(dict.fromkeys(v["value"] for v in ctx["candidates"].get("feature", [])))}
    return {"schemaVersion": 1, "product": product, "platforms": result}
