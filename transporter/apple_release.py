"""Distribute an existing signed archive and submit one exact version for manual release."""
import os
import plistlib
import re
import subprocess
import tempfile
import time
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from .apple_client import attrs, first, project_file, ref
from .apple_media import relation

PLATFORMS = {"IOS": ("ios", "iPhoneOS"), "TV_OS": ("appletvos", "AppleTVOS"),
             "VISION_OS": ("visionos", "XROS"), "MAC_OS": ("macos", "MacOSX")}


def find_build(api, app_id, config):
    number = str(config.get("buildNumber", ""))
    if not number:
        return None
    trains = api.list("/v1/preReleaseVersions", {"filter[app]": app_id, "filter[version]": config["version"],
                                                "filter[platform]": config["platform"]})
    train = first(trains, "platform and marketing version")
    if train:
        builds = api.list("/v1/preReleaseVersions/" + train["id"] + "/builds")
        return first([b for b in builds if attrs(b).get("version") == number], "build number")
    return None


def delivery_status(api, app_id, cfg):
    receipts = api.list("/v1/apps/" + app_id + "/buildUploads",
                        {"filter[cfBundleShortVersionString]": cfg["version"],
                         "filter[cfBundleVersion]": str(cfg["buildNumber"]), "filter[platform]": cfg["platform"]})
    if not receipts:
        return {}
    current = max(receipts, key=lambda row: attrs(row).get("createdDate") or "")
    return {"uploadId": current["id"], "uploadState": (attrs(current).get("state") or {}).get("state")}


def inspect_ipa(archive, config):
    try:
        with ZipFile(archive) as ipa:
            matches = [n for n in ipa.namelist() if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n)]
            if len(matches) != 1 or ipa.getinfo(matches[0]).file_size > 8 * 1024 * 1024:
                raise ValueError("Expected exactly one app bundle with Info.plist in the signed IPA.")
            info = plistlib.loads(ipa.read(matches[0]))
    except (BadZipFile, plistlib.InvalidFileException):
        raise ValueError("Invalid IPA or app Info.plist.") from None
    for k, v in {"CFBundleIdentifier": config["bundleId"], "CFBundleShortVersionString": config["version"],
                 "CFBundleVersion": config["buildNumber"]}.items():
        if str(info.get(k, "")) != str(v):
            raise ValueError(f"IPA {k} does not match the manifest.")
    expected = PLATFORMS[config["platform"]][1].lower()
    if expected not in [p.lower() for p in info.get("CFBundleSupportedPlatforms", [])]:
        raise ValueError("IPA platform does not match the manifest.")


def release_artifact(config, root):
    if not config.get("artifact") or not config.get("buildNumber"):
        raise ValueError("Apple upload requires an existing signed artifact and its exact buildNumber.")
    artifact = project_file(root, config["artifact"])
    if config["platform"] == "MAC_OS":
        if artifact.suffix.lower() != ".pkg":
            raise ValueError("Apple macOS upload expects a signed .pkg.")
    else:
        inspect_ipa(artifact, config)
    return artifact


def upload(api, app_id, config, root, credentials):
    artifact = release_artifact(config, root)
    platform = config["platform"]
    build = find_build(api, app_id, config)
    if build:
        state = attrs(build).get("processingState")
        return {"status": "uploaded" if state == "VALID" else "partial", "buildId": build["id"],
                "processingState": state, "existing": True, "gaps": [] if state == "VALID" else ["Check this build in TestFlight."]}
    receipt = delivery_status(api, app_id, config)
    if receipt and receipt["uploadState"] != "FAILED":
        return {"status": "partial", **receipt, "gaps": ["An Apple delivery already exists. Check its activity in TestFlight before retrying."]}
    key_id = credentials["keyId"]
    if not re.fullmatch(r"[A-Za-z0-9]+", key_id):
        raise ValueError("Invalid Apple keyId.")
    key = Path(credentials["keyPath"]).expanduser().resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="transporter-apple-") as temporary:
        key_dir = Path(temporary) / "private_keys"
        key_dir.mkdir(mode=0o700)
        (key_dir / f"AuthKey_{key_id}.p8").symlink_to(key)
        command = ["xcrun", "altool", "--upload-package", str(artifact),
                   "--platform", PLATFORMS[platform][0], "--apple-id", app_id,
                   "--bundle-id", config["bundleId"], "--bundle-version", str(config["buildNumber"]),
                   "--bundle-short-version-string", config["version"], "--api-key", key_id,
                   "--api-issuer", credentials["issuerId"], "--wait"]
        try:
            run = subprocess.run(command, cwd=temporary, env={**os.environ, "API_PRIVATE_KEYS_DIR": str(key_dir)},
                                 capture_output=True, timeout=7200, check=False)
        except FileNotFoundError:
            raise RuntimeError("Binary delivery needs xcrun altool from Xcode on macOS.") from None
        except subprocess.TimeoutExpired:
            raise RuntimeError("Apple upload timed out. Check TestFlight activity before retrying.") from None
    if run.returncode:
        raise RuntimeError(f"altool returned {run.returncode}. Check the package signature, key permissions and TestFlight delivery activity.")
    return {"status": "uploaded", "processingState": "awaiting read-back", "buildNumber": str(config["buildNumber"]),
            "gaps": ["Run verify to check the processed build."]}


def wait_for_build(api, app_id, config, build):
    for delay in (0, 3, 6, 12, 24):
        if build and attrs(build).get("processingState") not in (None, "PROCESSING"):
            break
        if delay:
            time.sleep(delay)
        build = find_build(api, app_id, config)
    return build


def save_manual_version(api, version, build):
    base = "/v1/appStoreVersions"
    path = base + "/" + version["id"]
    attached = api.get(path + "/build", optional=True)
    if attached and (not build or attached["id"] != build["id"]):
        raise ValueError("A different build is already attached. Select the intended build on the version page.")
    changes = {} if attrs(version).get("releaseType") == "MANUAL" else {"releaseType": "MANUAL"}
    relationships = {"build": ref("builds", build["id"])} if build and not attached else None
    if changes or relationships:
        api.update(base, version, changes, relationships)
    confirmed = api.get(path)
    attached = api.get(path + "/build", optional=True)
    if (attrs(confirmed).get("releaseType") != "MANUAL"
            or (attached and attached["id"]) != (build and build["id"])):
        raise RuntimeError("Apple has not confirmed the selected build and manual release.")
    return confirmed, attached


def review_submission(api, app_id, platform, version_id, purchases):
    submissions = api.list("/v1/apps/" + app_id + "/reviewSubmissions", {
        "filter[platform]": platform, "include": "appStoreVersionForReview"})
    required = {p["versionId"] for p in purchases.values() if p["versionState"] in {
        "PREPARE_FOR_SUBMISSION", "READY_FOR_REVIEW", "WAITING_FOR_REVIEW", "IN_REVIEW"}}
    allowed = {p["versionId"] for p in purchases.values()}
    matches = []
    for submission in submissions:
        state = attrs(submission).get("state")
        linked_version = relation(submission, "appStoreVersionForReview")
        if linked_version != version_id and (linked_version or state != "READY_FOR_REVIEW"):
            continue
        rows = api.list("/v1/reviewSubmissions/" + submission["id"] + "/items",
                        {"include": "appStoreVersion,inAppPurchaseVersion"})
        rows = [r for r in rows if attrs(r).get("state") != "REMOVED"]
        version_items = [r["id"] for r in rows if relation(r, "appStoreVersion") == version_id]
        if not version_items and linked_version != version_id:
            continue
        purchase_items = {pid for r in rows if (pid := relation(r, "inAppPurchaseVersion"))}
        items_match = (len(version_items) == 1 and len(rows) == 1 + len(purchase_items)
                       and required <= purchase_items <= allowed)
        details = {"id": submission["id"], "state": state, "versionItemId": version_items[0] if version_items else None,
                   "purchaseVersionIds": sorted(purchase_items), "itemsMatch": items_match}
        matches.append(((state != "COMPLETE", attrs(submission).get("submittedDate") or ""), details))
    if not matches:
        return None
    newest = max(order for order, _ in matches)
    return first([details for order, details in matches if order == newest], "latest review submission for this version")


def submit(api, app, config, version, build, purchases):
    app_id = app["id"]
    expected = {("appStoreVersion", version["id"])} | {("inAppPurchaseVersion", i) for i in purchases}
    base = "/v1/reviewSubmissions"
    params = {"filter[platform]": config["platform"], "filter[state]": "READY_FOR_REVIEW"}
    draft = first(api.list("/v1/apps/" + app_id + "/reviewSubmissions", params), "open review submission")

    def read_items(submission):
        rows = api.list(base + "/" + submission["id"] + "/items", {"include": "appStoreVersion,inAppPurchaseVersion"})
        known = {(k, relation(r, k)) for r in rows for k in ("appStoreVersion", "inAppPurchaseVersion")
                 if relation(r, k)}
        if len(known) != len(rows) or known - expected:
            raise ValueError("The open Apple submission contains other review items. Resolve it in App Review before submitting.")
        return known

    present = read_items(draft) if draft else set()
    save_manual_version(api, version, build)
    if not draft:
        draft = api.create(base, "reviewSubmissions", {"platform": config["platform"]}, {"app": ref("apps", app_id)})
    for k, identifier in sorted(expected - present):
        target = "appStoreVersions" if k == "appStoreVersion" else "inAppPurchaseVersions"
        api.create("/v1/reviewSubmissionItems", "reviewSubmissionItems",
                   relationships={"reviewSubmission": ref("reviewSubmissions", draft["id"]), k: ref(target, identifier)})
    if read_items(draft) != expected:
        raise RuntimeError("Apple review items differ from the manifest. Inspect this draft in App Review.")
    result = api.update(base, draft, {"submitted": True})
    state = attrs(result).get("state")
    ok = state in {"WAITING_FOR_REVIEW", "IN_REVIEW", "COMPLETING", "COMPLETE"}
    return {"status": "submitted" if ok else "partial", "submissionId": draft["id"], "state": state,
            "releaseType": "MANUAL", "buildId": build["id"], "gaps": [] if ok else ["Check the review submission state."]}
