"""App Store Connect adapter for the transporter CLI."""
from .apple_client import ApiError, Client, attrs, changed, first, project_file, ref
from .assets import validate_asset
from .apple_media import Screenshots
from .apple_purchases import app_commerce, sync_purchases, validate_commerce, validate_purchase
from .apple_release import (PLATFORMS, delivery_status, find_build, release_artifact, review_submission,
                            save_manual_version, submit, upload, wait_for_build)

INFO = {"name": "name", "subtitle": "subtitle", "privacyUrl": "privacyPolicyUrl",
        "privacyChoicesUrl": "privacyChoicesUrl"}
VERSION = {"description": "description", "keywords": "keywords", "promotionalText": "promotionalText",
           "marketingUrl": "marketingUrl", "supportUrl": "supportUrl", "whatsNew": "whatsNew"}
CONTACT = ("contactFirstName", "contactLastName", "contactEmail", "contactPhone")
DEMO_ACCOUNT = ("demoAccountName", "demoAccountPassword")
CATEGORIES = ("primaryCategory", "secondaryCategory", "primarySubcategoryOne", "primarySubcategoryTwo",
              "secondarySubcategoryOne", "secondarySubcategoryTwo")
EDITABLE = {"PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED", "METADATA_REJECTED", "INVALID_BINARY"}
IN_REVIEW = {"WAITING_FOR_REVIEW", "IN_REVIEW", "PENDING_DEVELOPER_RELEASE", "READY_FOR_DISTRIBUTION"}
RELEASE_HISTORY = {"READY_FOR_DISTRIBUTION", "READY_FOR_SALE", "REPLACED_WITH_NEW_VERSION",
                   "DEVELOPER_REMOVED_FROM_SALE", "REMOVED_FROM_SALE", "PROCESSING_FOR_DISTRIBUTION",
                   "PROCESSING_FOR_APP_STORE"}
FIRST_IAP_PATH = ("Add the app version for review, then go to Monetization > In-App Purchases, click Edit and "
                  "Add for Review to add the first purchases to the same draft submission.")


def values(locale, fields):
    result = {dest: locale[k] for k, dest in fields.items() if locale.get(k)}
    if isinstance(result.get("keywords"), list):
        result["keywords"] = ",".join(result["keywords"])
    return result


def app_for(api, cfg):
    bundle = cfg.get("bundleId")
    if not bundle:
        raise ValueError("Configure the Apple bundleId.")
    if cfg.get("appId"):
        if not str(cfg["appId"]).isdigit():
            raise ValueError("apple.appId must be the numeric App Store Connect Apple ID.")
        app = api.get("/v1/apps/" + str(cfg["appId"]), optional=True)
    else:
        app = first(api.list("/v1/apps", {"filter[bundleId]": bundle}), bundle)
    if not app:
        raise ValueError("App record unavailable. Create or locate it under App Store Connect > Apps and check key permissions.")
    for key in ("bundleId", "sku", "primaryLocale"):
        if cfg.get(key) and cfg[key] != attrs(app).get(key):
            raise ValueError(f"App Store Connect {key} does not match the manifest.")
    return app


def sync_row(api, path, kind, row, desired, create_attrs, relationships, write, gaps, label):
    if row:
        delta = changed(row, desired)
        if delta and write:
            return api.update(path, row, delta)
        if delta:
            gaps.append(f"{label}: Apple values differ for {', '.join(sorted(delta))}.")
        return row
    if write:
        return api.create(path, kind, {**create_attrs, **desired}, relationships)
    gaps.append(f"{label}: Apple record is missing.")
    return None


def plan(cfg, root, media_checks=None):
    gaps = []
    invalid = []
    asset_issues = []
    invalid_groups = set()
    invalid_review_images = set()
    locales = cfg.get("locales", {})
    purchases = cfg.get("purchases", [])
    try:
        validate_commerce(cfg, app=True)
    except ValueError as exc:
        invalid.append(str(exc))
    for label in ("bundleId", "version"):
        if not cfg.get(label):
            gaps.append("Set apple." + label)
    checked_assets = {}

    def check_image(path, group):
        key = (path, group)
        if key not in checked_assets:
            try:
                file = project_file(root, path)
                issues = [f"{path}: {issue}" for issue in validate_asset(file, "apple", group)]
            except ValueError as exc:
                issues = [str(exc)]
            asset_issues.extend(issues)
            checked_assets[key] = not issues
        return checked_assets[key]

    for locale, data in locales.items():
        for group, paths in data.get("screenshots", {}).items():
            if len(paths) > 10 or len(set(paths)) != len(paths):
                asset_issues.append(f"{group}: provide up to ten distinct screenshot paths.")
                invalid_groups.add((locale, group))
            for path in paths:
                if not check_image(path, group):
                    invalid_groups.add((locale, group))
    for purchase in purchases:
        try:
            validate_purchase(purchase)
        except ValueError as exc:
            invalid.append(str(exc))
        if purchase.get("reviewScreenshot") and not check_image(purchase["reviewScreenshot"], "reviewScreenshot"):
            invalid_review_images.add(purchase.get("productId"))
    if media_checks is None:
        invalid.extend(asset_issues)
    else:
        media_checks.update(issues=asset_issues, groups=invalid_groups, purchases=invalid_review_images)
    return {"status": "planned", "platform": cfg["platform"], "bundleId": cfg.get("bundleId"), "version": cfg.get("version"),
            "locales": {k: {"fields": sorted(values(v, {**INFO, **VERSION})),
                            "screenshots": {s: len(p) for s, p in v.get("screenshots", {}).items()}}
                        for k, v in locales.items()},
            "purchases": [p.get("productId") for p in purchases], "artifact": cfg.get("artifact"),
            "buildNumber": cfg.get("buildNumber"), "gaps": gaps + invalid, "invalidInputs": invalid}


def select_version(api, cfg, app_id, write, gaps):
    matches = api.list("/v1/apps/" + app_id + "/appStoreVersions",
                       {"filter[platform]": cfg["platform"], "filter[versionString]": cfg["version"]})
    version = first([r for r in matches if attrs(r).get("platform") == cfg["platform"]
                     and attrs(r).get("versionString") == cfg["version"]], "App Store version")
    if not version and write:
        return api.create("/v1/appStoreVersions", "appStoreVersions",
                          {"platform": cfg["platform"], "versionString": cfg["version"], "releaseType": "MANUAL"},
                          {"app": ref("apps", app_id)})
    if not version:
        gaps.append(f"Apple {cfg['platform']} version {cfg['version']} is missing. Run apply to create its draft.")
    return version


def draft_notes(cfg):
    notes = {}
    locales = cfg.get("locales", {})
    if not isinstance(locales, dict):
        raise ValueError("Apple locales must be a mapping of language codes to listings.")
    for locale, listing in locales.items():
        if not isinstance(listing, dict):
            raise ValueError(f"{locale} must contain an Apple listing.")
        value = listing.get("whatsNew")
        if value is not None and (not isinstance(value, str) or len(value) > 4000):
            raise ValueError(f"{locale}.whatsNew must be text up to 4000 characters.")
        if value and value.strip():
            notes[locale] = value
    return notes


def draft_version_state(version):
    state = attrs(version).get("appVersionState") or attrs(version).get("appStoreState")
    if state not in EDITABLE:
        raise ValueError(f"The target Apple version is not an editable draft ({state or 'unknown state'}).")
    return state


def validate_draft_build(build):
    fields = attrs(build)
    if fields.get("expired") or fields.get("buildAudienceType") == "INTERNAL_ONLY":
        raise ValueError("The selected build is expired or internal-only. Use an App Store-eligible build.")
    if fields.get("processingState") in {"FAILED", "INVALID"}:
        raise ValueError("Apple rejected this build. Check the delivery in TestFlight and use a new build number.")


def sync_draft_notes(api, app_id, cfg, version, notes):
    if not notes:
        return []
    history = api.list("/v1/apps/" + app_id + "/appStoreVersions", {"filter[platform]": cfg["platform"]})
    if not any(r["id"] != version["id"] and attrs(r).get("platform") == cfg["platform"]
               and ({attrs(r).get("appVersionState"), attrs(r).get("appStoreState")} & RELEASE_HISTORY) for r in history):
        return sorted(notes)
    path = "/v1/appStoreVersionLocalizations"
    version_id = version["id"]
    version_locales = "/v1/appStoreVersions/" + version_id + "/appStoreVersionLocalizations"
    by_locale = {attrs(r)["locale"]: r for r in api.list(version_locales)}
    for locale, text in notes.items():
        sync_row(api, path, "appStoreVersionLocalizations", by_locale.get(locale), {"whatsNew": text},
                 {"locale": locale}, {"appStoreVersion": ref("appStoreVersions", version_id)}, True, [], locale)
    verified = {attrs(r)["locale"]: attrs(r).get("whatsNew") for r in api.list(version_locales)}
    if any(verified.get(locale) != text for locale, text in notes.items()):
        raise RuntimeError("Apple has not confirmed the localized What's New text.")
    return []


def draft(api, cfg, app_id, root, credentials):
    if not cfg.get("buildNumber"):
        raise ValueError("Set the exact Apple buildNumber for the draft.")
    notes = draft_notes(cfg)
    version = select_version(api, cfg, app_id, False, [])
    if version:
        draft_version_state(version)
    build = find_build(api, app_id, cfg)
    validate_draft_build(build or {})
    delivery = {}
    if not build:
        if cfg.get("artifact"):
            release_artifact(cfg, root)
        else:
            delivery = delivery_status(api, app_id, cfg)
            if not delivery or delivery["uploadState"] == "FAILED":
                raise ValueError("Provide the signed artifact or the exact build already delivered to App Store Connect.")
    if not version:
        try:
            version = select_version(api, cfg, app_id, True, [])
        except ApiError as exc:
            if exc.status != 409 or not (version := select_version(api, cfg, app_id, False, [])):
                raise
        draft_version_state(version)
    version_path = "/v1/appStoreVersions/" + version["id"]
    attached = api.get(version_path + "/build", optional=True)
    if attached and (not build or attached["id"] != build["id"]):
        raise ValueError("A different build is already attached. Select the intended build on the version page.")
    if not build and not delivery:
        delivery = upload(api, app_id, cfg, root, credentials)
    build = wait_for_build(api, app_id, cfg, build)
    validate_draft_build(build or {})
    processing = attrs(build or {}).get("processingState") or delivery.get("processingState")
    ready = build if processing == "VALID" else None
    current = api.get(version_path)
    draft_version_state(current)
    skipped = sync_draft_notes(api, app_id, cfg, current, notes)
    confirmed, attached = save_manual_version(api, current, ready)
    state = draft_version_state(confirmed)
    if attrs(confirmed).get("versionString") != cfg["version"] or attrs(confirmed).get("platform") != cfg["platform"]:
        raise RuntimeError("Apple returned a different platform or version while verifying the draft.")
    base = "https://appstoreconnect.apple.com/apps/" + app_id + "/distribution"
    return {"status": "draft" if attached else "partial", "scope": "App Store Connect version",
            "appId": app_id, "versionId": confirmed["id"], "versionState": state,
            "platform": cfg["platform"], "version": cfg["version"], "buildNumber": str(cfg["buildNumber"]),
            "buildId": build and build["id"], "attachedBuildId": attached and attached["id"],
            "processingState": processing, "releaseType": "MANUAL",
            "verifiedWhatsNewLocales": sorted(set(notes) - set(skipped)), "skippedWhatsNewLocales": skipped,
            "consoleUrl": base + "/ios/version/inflight" if cfg["platform"] == "IOS" else base,
            **{k: delivery[k] for k in ("uploadId", "uploadState") if k in delivery},
            "gaps": [] if attached else ["Apple is processing the build. Run draft again to attach it when valid."]}


def sync_listings(api, app_id, cfg, version, write, media, gaps):
    locales = cfg.get("locales", {})
    path = "/v1/appStoreVersionLocalizations"
    rel = {"appStoreVersion": ref("appStoreVersions", version["id"])}
    rows = api.list("/v1/appStoreVersions/" + version["id"] + "/appStoreVersionLocalizations") if locales else []
    by_locale = {attrs(r)["locale"]: r for r in rows}
    for locale, spec in locales.items():
        desired = values(spec, VERSION)
        if not desired and not spec.get("screenshots"):
            continue
        row = sync_row(api, path, "appStoreVersionLocalizations", by_locale.get(locale), desired,
                       {"locale": locale}, rel, write, gaps, locale + " version")
        if row:
            media.sync(row, spec.get("screenshots", {}))

    categories = {k: cfg[k] for k in CATEGORIES if cfg.get(k)}
    if not any(values(v, INFO) for v in locales.values()) and not categories:
        return
    infos = api.list("/v1/apps/" + app_id + "/appInfos")
    editable = [r for r in infos if (attrs(r).get("state") or attrs(r).get("appStoreState")) in EDITABLE]
    version_state = attrs(version).get("appVersionState") or attrs(version).get("appStoreState")
    same_state = [r for r in infos if (attrs(r).get("state") or attrs(r).get("appStoreState")) == version_state]
    info = first(same_state or (editable if version_state in EDITABLE else []) or infos, "app information")
    if not info:
        gaps.append("Apple app information is missing.")
        return
    category_changes = {}
    for key, value in categories.items():
        current = api.get("/v1/appInfos/" + info["id"] + "/" + key, optional=True)
        if not current or current["id"] != value:
            category_changes[key] = ref("appCategories", value)
    if category_changes:
        if write and editable:
            api.update("/v1/appInfos", info, {}, category_changes)
        else:
            gaps.append("Apple app information differs for " + ", ".join(category_changes))
    if not any(values(v, INFO) for v in locales.values()):
        return
    rows = api.list("/v1/appInfos/" + info["id"] + "/appInfoLocalizations")
    by_locale = {attrs(r)["locale"]: r for r in rows}
    for locale, spec in locales.items():
        desired = values(spec, INFO)
        if desired:
            sync_row(api, "/v1/appInfoLocalizations", "appInfoLocalizations", by_locale.get(locale), desired,
                     {"locale": locale}, {"appInfo": ref("appInfos", info["id"])}, write and bool(editable),
                     gaps, locale + " app information")


def sync_review(api, version, cfg, credentials, write, gaps, for_review=False):
    contact_fields = CONTACT + DEMO_ACCOUNT + ("demoAccountRequired",)
    desired = {k: credentials["reviewContact"][k] for k in contact_fields
               if credentials.get("reviewContact", {}).get(k) not in (None, "")}
    if cfg.get("reviewNotes"):
        desired["notes"] = cfg["reviewNotes"]
    missing_contact_fields = None
    if desired or for_review:
        try:
            row = api.get("/v1/appStoreVersions/" + version["id"] + "/appStoreReviewDetail", optional=True)
        except ApiError as exc:
            if exc.status != 403 or not for_review:
                raise
        else:
            if desired:
                sync_row(api, "/v1/appStoreReviewDetails", "appStoreReviewDetails", row, desired, {},
                         {"appStoreVersion": ref("appStoreVersions", version["id"])}, write, gaps, "App review details")
            if for_review:
                contact = attrs(row) if row else {}
                required = CONTACT + DEMO_ACCOUNT if contact.get("demoAccountRequired") else CONTACT
                missing_contact_fields = [field for field in required if not str(contact.get(field) or "").strip()]
    if cfg.get("copyright"):
        delta = changed(version, {"copyright": cfg["copyright"]})
        if delta and write:
            api.update("/v1/appStoreVersions", version, delta)
        elif delta:
            gaps.append("Apple version copyright differs.")
    return missing_contact_fields


def readiness(api, cfg, version, build, details, gaps, territory_count, missing_contact_fields, media_issues):
    base = "https://appstoreconnect.apple.com/apps/" + details["appId"] + "/distribution"
    links = {"version": base + "/ios/version/inflight" if cfg["platform"] == "IOS" else base,
             "appPrivacy": base + "/privacy", "availability": base + "/pricing",
             "purchases": base + "/iaps", "appReview": base + "/reviewsubmissions"}
    unconfirmed = []

    def requires_console(check, message, link):
        unconfirmed.append({"check": check, "message": message, "url": links[link]})

    requires_console("appPrivacy", "Verify that the app's data-collection answers are published in App Privacy.", "appPrivacy")
    if territory_count is None:
        requires_console("availability", "The key cannot read availability. Verify the app's countries and regions.", "availability")
    if media_issues:
        requires_console("localMedia", "Some local screenshots could not be compared. Check their placements and order in App Store Connect.", "version")
        details["localMediaIssues"] = media_issues
    details.update({"version": cfg["version"], "platform": cfg["platform"], "buildNumber": cfg.get("buildNumber"),
                    "availableTerritoryCount": territory_count, "consoleLinks": links, "unconfirmed": unconfirmed})
    if version:
        version_id = version["id"]
        details["releaseType"] = attrs(version).get("releaseType")
        if details["releaseType"] != "MANUAL":
            gaps.append("Select manual release on the App Store version page.")
        if missing_contact_fields is None:
            requires_console("reviewContact", "The key cannot read review contacts. Verify App Review Information on the version page.", "version")
        elif missing_contact_fields:
            gaps.append("Complete App Review Information on the version page. Missing fields: " + ", ".join(missing_contact_fields) + ".")
        try:
            attached = api.get("/v1/appStoreVersions/" + version_id + "/build", optional=True)
        except ApiError as exc:
            if exc.status != 403:
                raise
            requires_console("attachedBuild", "The key cannot read the attached build. Verify the build on the version page.", "version")
        else:
            details["attachedBuildId"] = attached and attached["id"]
            if not attached:
                gaps.append("Attach the exact uploaded build to the App Store version.")
            elif build and attached["id"] != build["id"]:
                gaps.append("A different build is attached to the App Store version. Select the manifest build before submitting.")
        try:
            submission = review_submission(api, details["appId"], cfg["platform"], version_id, details.get("purchases", {}))
        except ApiError as exc:
            if exc.status != 403:
                raise
            requires_console("reviewSubmission", "The key cannot read the review submission. Verify its items in App Review.", "appReview")
        else:
            details["reviewSubmission"] = submission
            if submission and not submission["itemsMatch"]:
                gaps.append("The review submission items differ from the manifest. Check the version and purchases in App Review.")
            elif not submission and details["versionState"] in IN_REVIEW:
                requires_console("reviewSubmission", "Apple returned no submission for this version. Verify its items in App Review.", "appReview")
    if details.get("firstPurchaseTypes"):
        requires_console("firstPurchases", FIRST_IAP_PATH, "purchases")
    return {"status": "partial" if gaps or unconfirmed else "verified", **details, "gaps": gaps}


def execute(action, manifest, root, credentials):
    cfg = dict(manifest["platforms"]["apple"])
    cfg["version"] = cfg.get("version") or manifest.get("product", {}).get("version")
    cfg["platform"] = cfg.get("platform") or "IOS"
    if cfg["platform"] not in PLATFORMS:
        raise ValueError("Unsupported Apple platform.")
    if action == "plan":
        return plan(cfg, root)
    if action not in {"connect", "apply", "verify", "readiness", "upload", "draft", "submit"}:
        raise ValueError(f"Unsupported Apple action {action}")
    api = Client(credentials)
    app = app_for(api, cfg)
    app_id = app["id"]
    if action == "connect":
        return {"status": "verified", "appId": app_id, "bundleId": attrs(app)["bundleId"],
                "scope": "read access to the bound app"}
    if not cfg.get("version"):
        raise ValueError("Configure the target Apple marketing version.")
    if action == "upload":
        return upload(api, app_id, cfg, root, credentials)
    if action == "draft":
        return draft(api, cfg, app_id, root, credentials)
    for_review = action == "readiness"
    media_checks = {} if for_review else None
    offline = plan(cfg, root, media_checks)
    if offline["invalidInputs"]:
        return {"status": "blocked", "gaps": offline["invalidInputs"], "appId": app_id}
    if media_checks and media_checks["issues"]:
        cfg["locales"] = {locale: {**spec, "screenshots": {group: paths
                          for group, paths in spec.get("screenshots", {}).items()
                          if (locale, group) not in media_checks["groups"]}}
                          for locale, spec in cfg.get("locales", {}).items()}
        cfg["purchases"] = [{key: value for key, value in spec.items()
                            if key != "reviewScreenshot" or spec["productId"] not in media_checks["purchases"]}
                            for spec in cfg.get("purchases", [])]
    gaps = []
    territory_count = app_commerce(api, app_id, cfg, gaps, for_review)
    version = select_version(api, cfg, app_id, action == "apply", gaps)
    state = (attrs(version).get("appVersionState") or attrs(version).get("appStoreState")) if version else None
    write = action == "apply"
    media = Screenshots(api, root, app_id, write and state in EDITABLE, gaps)
    missing_contact_fields = None
    if version:
        sync_listings(api, app_id, cfg, version, media.write, media, gaps)
        missing_contact_fields = sync_review(api, version, cfg, credentials, media.write, gaps, for_review)
    purchase_media = Screenshots(api, root, app_id, write, gaps)
    pending, first_purchase_types, purchase_states = sync_purchases(api, app_id, cfg.get("purchases", []),
                                                                   purchase_media, write, gaps, sync_row)
    details = {"appId": app_id, "versionId": version and version["id"], "versionState": state}
    if purchase_states:
        details["purchases"] = purchase_states
    if first_purchase_types:
        details["firstPurchaseTypes"] = first_purchase_types
        details["reviewPath"] = FIRST_IAP_PATH
    build = None
    if action in {"verify", "readiness", "submit"} and cfg.get("buildNumber"):
        build = find_build(api, app_id, cfg)
        details["buildId"] = build and build["id"]
        details["processingState"] = build and attrs(build).get("processingState")
        if not build or attrs(build).get("processingState") != "VALID":
            if not build:
                details.update(delivery_status(api, app_id, cfg))
            gaps.append("The exact Apple build has not completed processing successfully in TestFlight.")
    if action in {"readiness", "submit"}:
        if not cfg.get("buildNumber"):
            gaps.append("Set apple.buildNumber to the exact CFBundleVersion for App Review.")
        if build and (attrs(build).get("expired") or attrs(build).get("buildAudienceType") == "INTERNAL_ONLY"):
            gaps.append("The selected build is expired or internal-only. Upload an App Store-eligible build.")
    if for_review:
        return readiness(api, cfg, version, build, details, gaps, territory_count, missing_contact_fields, media_checks["issues"])
    if action == "submit":
        if first_purchase_types:
            gaps.append("First IAP submission must be completed in App Store Connect. " + FIRST_IAP_PATH)
        if gaps or not version or not build:
            return {"status": "blocked", **details, "gaps": gaps}
        if state in IN_REVIEW:
            attached = api.get("/v1/appStoreVersions/" + version["id"] + "/build", optional=True)
            if attached and attached["id"] == build["id"] and attrs(version).get("releaseType") == "MANUAL" and not pending:
                return {"status": "submitted", **details, "releaseType": "MANUAL", "gaps": []}
            return {"status": "blocked", **details, "gaps": ["The version is already in review or distributed. Inspect its selected build, purchases and release setting."]}
        if state not in EDITABLE | {"READY_FOR_REVIEW"}:
            return {"status": "blocked", **details, "gaps": [f"Apple version is in state {state}; check App Review."]}
        return submit(api, app, cfg, version, build, pending)
    return {"status": "partial" if gaps else ("applied" if write else "verified"), **details, "gaps": gaps}
