"""Reconcile App Store screenshot placements and review-only artwork."""
import hashlib
from .apple_client import attrs, first, project_file, ref


def digest(file, algorithm):
    hasher = hashlib.new(algorithm)
    with file.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def relation(row, name):
    link = row.get("relationships", {}).get(name, {}).get("data") or {}
    return link.get("id")


class Screenshots:
    def __init__(self, api, root, app_id, write, gaps):
        self.api, self.root, self.app_id = api, root, app_id
        self.write, self.gaps = write, gaps
        self.library = None

    def legacy_upload(self, row, file, checksum, endpoint, kind, relationships):
        if not row and self.write:
            row = self.api.create(endpoint, kind, {"fileName": file.name, "fileSize": file.stat().st_size},
                                  relationships)
        if not row:
            self.gaps.append(f"Missing Apple image {file.name}")
            return None
        state = attrs(row).get("assetDeliveryState", {}).get("state")
        if state == "AWAITING_UPLOAD" and self.write:
            self.api.transfer(file, attrs(row).get("uploadOperations"))
            row = self.api.update(endpoint, row, {"uploaded": True, "sourceFileChecksum": checksum})
            row = self.api.get(endpoint + "/" + row["id"])
            state = attrs(row).get("assetDeliveryState", {}).get("state")
        if state != "COMPLETE" or (attrs(row).get("sourceFileChecksum") or "").lower() != checksum:
            self.gaps.append(f"{file.name}: Apple image delivery {state}; recheck the upload and its checksum.")
            return None
        return row

    def review(self, product, relative):
        file = project_file(self.root, relative)
        checksum = digest(file, "md5")
        row = self.api.get("/v2/inAppPurchases/" + product["id"] + "/appStoreReviewScreenshot", optional=True)
        if row and (attrs(row).get("sourceFileChecksum") or "").lower() != checksum:
            a = attrs(row)
            resume = (a.get("assetDeliveryState", {}).get("state") == "AWAITING_UPLOAD"
                      and a.get("fileName") == file.name and a.get("fileSize") == file.stat().st_size)
            if not resume:
                self.gaps.append(f"{file.name}: the IAP already has a different review image. Replace it in its Review Information section, then verify.")
                return
        self.legacy_upload(row, file, checksum, "/v1/inAppPurchaseAppStoreReviewScreenshots",
                           "inAppPurchaseAppStoreReviewScreenshots", {"inAppPurchaseV2": ref("inAppPurchases", product["id"])})

    def sync(self, localization, groups):
        for group, paths in groups.items():
            if not paths and self.write:
                continue
            previous = len(self.gaps)
            files = [project_file(self.root, path) for path in paths]
            if group.startswith(("APP_", "IMESSAGE_APP_")):
                self.legacy(localization, group, files)
            else:
                self.placements(localization, group, files)
            locale = attrs(localization).get("locale") or localization["id"]
            self.gaps[previous:] = [f"{locale}: {gap}" for gap in self.gaps[previous:]]

    def legacy(self, localization, group, files):
        base = "/v1/appScreenshotSets"
        sets = self.api.list("/v1/appStoreVersionLocalizations/" + localization["id"] + "/appScreenshotSets")
        row = first([r for r in sets if attrs(r).get("screenshotDisplayType") == group], group)
        if not row and self.write:
            row = self.api.create(base, "appScreenshotSets", {"screenshotDisplayType": group},
                                  {"appStoreVersionLocalization": ref("appStoreVersionLocalizations", localization["id"])})
        if not row:
            if files:
                self.gaps.append(f"Missing screenshot set {group}")
            return
        url = base + "/" + row["id"] + "/appScreenshots"
        rows = self.api.list(url)
        ordered = []
        for file in files:
            checksum = digest(file, "md5")
            matches = [r for r in rows if attrs(r).get("sourceFileChecksum") == checksum]
            if not matches:
                matches = [r for r in rows if attrs(r).get("fileName") == file.name
                           and attrs(r).get("fileSize") == file.stat().st_size
                           and attrs(r).get("assetDeliveryState", {}).get("state") == "AWAITING_UPLOAD"]
            item = self.legacy_upload(first(matches, file.name), file, checksum, "/v1/appScreenshots",
                                      "appScreenshots", {"appScreenshotSet": ref("appScreenshotSets", row["id"])})
            if item:
                ordered.append(item["id"])
        if len(ordered) != len(files):
            return
        current = [r["id"] for r in self.api.list(url)]
        order = self.order(ordered, current, group)
        if order and self.write:
            self.api.request("PATCH", base + "/" + row["id"] + "/relationships/appScreenshots",
                             {"data": [{"type": "appScreenshots", "id": i} for i in order]})

    def order(self, specified, current, group):
        if len(set(specified)) != len(specified):
            raise ValueError(f"Duplicate screenshot content in Apple group {group}")
        if any(i not in current for i in specified):
            self.gaps.append(f"Apple has not indexed every requested placement in {group}. Re-run apply.")
            return None
        extra = [i for i in current if i not in specified]
        if not self.write and extra:
            self.gaps.append(f"{group}: expected {len(specified)} screenshots, Apple has {len(current)}. "
                             f"Expected IDs in order: {', '.join(specified)}. Actual order: {', '.join(current)}. "
                             "Reconcile additional placements in Media Manager.")
        order = specified + extra
        if order == current:
            return None
        if not self.write:
            if not extra:
                self.gaps.append(f"{group}: expected screenshot order {', '.join(specified)}, Apple order {', '.join(current)}.")
        return order

    def image(self, file):
        if self.library is None:
            self.library = self.api.get("/v1/apps/" + self.app_id + "/assetLibrary")["id"]
        name = "sha256-" + digest(file, "sha256")
        rows = self.api.list("/v1/appAssetLibraries/" + self.library + "/images", {"filter[referenceName]": name})
        row = first([r for r in rows if attrs(r).get("referenceName") == name], name)
        base = "/v1/appAssetLibraryImages"
        if not row and self.write:
            row = self.api.create(base, "appAssetLibraryImages", {
                "fileName": file.name, "fileSize": file.stat().st_size, "category": "APP_SCREENSHOTS_AND_PREVIEWS",
                "referenceName": name}, {"assetLibrary": ref("appAssetLibraries", self.library)})
        if not row:
            self.gaps.append(f"Missing library image {file.name}")
            return None
        size = attrs(row).get("fileSize")
        if size is not None and size != file.stat().st_size:
            self.gaps.append(f"{file.name}: the Apple library record has a different size. Inspect its reference name.")
            return None
        if attrs(row).get("state") == "AWAITING_UPLOAD" and self.write:
            full = self.api.get(base + "/" + row["id"])
            self.api.transfer(file, attrs(full).get("uploadOperations"))
            self.api.update(base, row, {"uploaded": True})
            row = self.api.get(base + "/" + row["id"])
        if attrs(row).get("state") not in ("COMPLETE", "PREPARE_FOR_SUBMISSION", "READY_FOR_REVIEW",
                                          "APPROVED", "IN_REVIEW", "WAITING_FOR_REVIEW", "ACCEPTED"):
            self.gaps.append(f"{file.name}: asset library state {attrs(row).get('state')}. Re-run apply after processing.")
            return None
        return row["id"]

    def placements(self, localization, group, files):
        path = "/v1/appStoreVersionLocalizations/" + localization["id"] + "/placements"
        params = {"filter[placementType]": "APP_SCREENSHOT", "filter[placementGroup]": group,
                  "include": "image", "sort": "placementGroupPosition"}
        rows = self.api.list(path, params)
        ordered = []
        for file in files:
            image_id = self.image(file)
            if not image_id:
                continue
            row = first([r for r in rows if relation(r, "image") == image_id], file.name)
            if not row and self.write:
                row = self.api.create("/v1/appAssetLibraryPlacements", "appAssetLibraryPlacements",
                                      {"placementType": "APP_SCREENSHOT", "placementGroup": group},
                                      {"image": ref("appAssetLibraryImages", image_id),
                                       "appStoreVersionLocalization": ref("appStoreVersionLocalizations", localization["id"])})
            if row:
                if attrs(row).get("state") in {"FAILED", "ASSET_PROCESSING"}:
                    self.gaps.append(f"{file.name}: Apple placement is {attrs(row)['state']}. Check Asset Library.")
                else:
                    ordered.append(row["id"])
            else:
                self.gaps.append(f"Missing {group} placement for {file.name}")
        if len(ordered) != len(files):
            return
        current = [r["id"] for r in self.api.list(path, params)]
        order = self.order(ordered, current, group)
        if order and self.write:
            self.api.create("/v1/appAssetLibraryPlacementOrderingRequests", "appAssetLibraryPlacementOrderingRequests",
                            {"placementGroup": group},
                            {"orderedPlacements": {"data": [{"type": "appAssetLibraryPlacements", "id": i} for i in order]},
                             "appStoreVersionLocalization": ref("appStoreVersionLocalizations", localization["id"])})
