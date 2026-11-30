"""App Store Connect adapter for the transporter CLI."""
from .apple_client import Client, attrs, changed, first, project_file, ref
from .assets import validate_asset
from .apple_media import Screenshots
from .apple_purchases import app_commerce, sync_purchases, validate_commerce, validate_purchase
from .apple_release import PLATFORMS, delivery_status, find_build, submit, upload

INFO = {"name": "name", "subtitle": "subtitle", "privacyUrl": "privacyPolicyUrl",
        "privacyChoicesUrl": "privacyChoicesUrl"}
VERSION = {"description": "description", "keywords": "keywords", "promotionalText": "promotionalText",
           "marketingUrl": "marketingUrl", "supportUrl": "supportUrl", "whatsNew": "whatsNew"}
CONTACT = ("contactFirstName", "contactLastName", "contactEmail", "contactPhone", "demoAccountName",
           "demoAccountPassword", "demoAccountRequired")
CATEGORIES = ("primaryCategory", "secondaryCategory", "primarySubcategoryOne", "primarySubcategoryTwo",
              "secondarySubcategoryOne", "secondarySubcategoryTwo")
EDITABLE = {"PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED", "METADATA_REJECTED", "INVALID_BINARY"}
IN_REVIEW = {"WAITING_FOR_REVIEW", "IN_REVIEW", "PENDING_DEVELOPER_RELEASE", "READY_FOR_DISTRIBUTION"}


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


def plan(cfg, root):
    gaps = []
    invalid = []
    locales = cfg.get("locales", {})
    purchases = cfg.get("purchases", [])
    try:
        validate_commerce(cfg, app=True)
    except ValueError as exc:
        invalid.append(str(exc))
    for label in ("bundleId", "version"):
        if not cfg.get(label):
            gaps.append("Set apple." + label)
    checked_assets = set()

    def check_image(path, group):
        if (path, group) in checked_assets:
            return
        checked_assets.add((path, group))
        try:
            file = project_file(root, path)
            invalid.extend(f"{path}: {issue}" for issue in validate_asset(file, "apple", group))
        except ValueError as exc:
            invalid.append(str(exc))

    for data in locales.values():
        for group, paths in data.get("screenshots", {}).items():
            if len(paths) > 10 or len(set(paths)) != len(paths):
                invalid.append(f"{group}: provide up to ten distinct screenshot paths.")
            for path in paths:
                check_image(path, group)
    for purchase in purchases:
        try:
            validate_purchase(purchase)
        except ValueError as exc:
            invalid.append(str(exc))
        if purchase.get("reviewScreenshot"):
            check_image(purchase["reviewScreenshot"], "reviewScreenshot")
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


def sync_review(api, version, cfg, credentials, write, gaps):
    desired = {k: credentials["reviewContact"][k] for k in CONTACT
               if credentials.get("reviewContact", {}).get(k) not in (None, "")}
    if cfg.get("reviewNotes"):
        desired["notes"] = cfg["reviewNotes"]
    if desired:
        row = api.get("/v1/appStoreVersions/" + version["id"] + "/appStoreReviewDetail", optional=True)
        sync_row(api, "/v1/appStoreReviewDetails", "appStoreReviewDetails", row, desired, {},
                 {"appStoreVersion": ref("appStoreVersions", version["id"])}, write, gaps, "App review details")
    if cfg.get("copyright"):
        delta = changed(version, {"copyright": cfg["copyright"]})
        if delta and write:
            api.update("/v1/appStoreVersions", version, delta)
        elif delta:
            gaps.append("Apple version copyright differs.")


def execute(action, manifest, root, credentials):
    cfg = dict(manifest["platforms"]["apple"])
    cfg["version"] = cfg.get("version") or manifest.get("product", {}).get("version")
    cfg["platform"] = cfg.get("platform") or "IOS"
    if cfg["platform"] not in PLATFORMS:
        raise ValueError("Unsupported Apple platform.")
    if action == "plan":
        return plan(cfg, root)
    if action not in {"connect", "apply", "verify", "upload", "submit"}:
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
    # Fail early on unreadable inputs, before any draft writes.
    offline = plan(cfg, root)
    if offline["invalidInputs"]:
        return {"status": "blocked", "gaps": offline["invalidInputs"], "appId": app_id}
    gaps = []
    app_commerce(api, app_id, cfg, gaps)
    version = select_version(api, cfg, app_id, action == "apply", gaps)
    state = (attrs(version).get("appVersionState") or attrs(version).get("appStoreState")) if version else None
    write = action == "apply"
    media = Screenshots(api, root, app_id, write and state in EDITABLE, gaps)
    if version:
        sync_listings(api, app_id, cfg, version, media.write, media, gaps)
        sync_review(api, version, cfg, credentials, media.write, gaps)
    purchase_media = Screenshots(api, root, app_id, write, gaps)
    pending, approved, purchase_states = sync_purchases(api, app_id, cfg.get("purchases", []), purchase_media,
                                                       write, gaps, sync_row)
    details = {"appId": app_id, "versionId": version and version["id"], "versionState": state}
    if purchase_states:
        details["purchases"] = purchase_states
        if pending and not approved:
            details["reviewPath"] = "Select the first purchases on the app version and submit them together in App Store Connect."
    build = None
    if action in {"verify", "submit"} and cfg.get("buildNumber"):
        build = find_build(api, app_id, cfg)
        details["buildId"] = build and build["id"]
        details["processingState"] = build and attrs(build).get("processingState")
        if not build or attrs(build).get("processingState") != "VALID":
            if not build:
                details.update(delivery_status(api, app_id, cfg))
            gaps.append("The exact Apple build has not completed processing successfully in TestFlight.")
    if action == "submit":
        if not cfg.get("buildNumber"):
            gaps.append("Set apple.buildNumber to the exact CFBundleVersion for App Review.")
        if build and (attrs(build).get("expired") or attrs(build).get("buildAudienceType") == "INTERNAL_ONLY"):
            gaps.append("The selected build is expired or internal-only. Upload an App Store-eligible build.")
        if pending and not approved:
            gaps.append("First IAP submission: select the purchases on the app version page and submit them together in App Store Connect.")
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
