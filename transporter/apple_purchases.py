"""Prepare and check one-time and non-renewing Apple purchases."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from .apple_client import ApiError, attrs, body, changed, first, ref
from .apple_media import relation

TYPES = {"CONSUMABLE", "NON_CONSUMABLE", "NON_RENEWING_SUBSCRIPTION"}
APPROVED = {"APPROVED", "ACCEPTED"}
DRAFT = "PREPARE_FOR_SUBMISSION"


def validate_commerce(p, app=False):
    if "price" in p:
        price = p["price"]
        try:
            amount = Decimal(str(price["customerPrice"]))
            region = price["baseTerritory"]
            valid = (amount.is_finite() and (amount >= 0 if app else amount > 0)
                     and isinstance(region, str) and len(region) == 3 and region.isupper())
        except (KeyError, TypeError, InvalidOperation):
            valid = False
        if not valid:
            raise ValueError("Apple price requires an Apple baseTerritory code and a valid customerPrice.")
    if "availability" in p:
        a = p["availability"]
        if not isinstance(a, dict) or not isinstance(a.get("availableInNewTerritories"), bool):
            raise ValueError("Apple availability needs a Boolean availableInNewTerritories.")
        territories = a.get("territories")
        if (not isinstance(territories, list) or not territories
                or not all(isinstance(v, str) and len(v) == 3 and v.isupper() for v in territories)):
            raise ValueError("Apple availability.territories needs a list of Apple territory codes.")


def validate_purchase(p):
    if p.get("type") not in TYPES:
        raise ValueError(f"{p.get('productId')}: configure the product type. Auto-renewable subscriptions require the Subscriptions workflow in App Store Connect.")
    if not all(p.get(k) for k in ("productId", "referenceName")):
        raise ValueError("Apple purchases need a productId and referenceName.")
    validate_commerce(p)


def active_prices(prices):
    today = datetime.now(timezone.utc).date().isoformat()
    return [r for r in prices if (attrs(r).get("startDate") or "") <= today
            and (attrs(r).get("endDate") or "9999") > today]


def app_availability(api, app_id):
    availability = api.get("/v1/apps/" + app_id + "/appAvailabilityV2", optional=True)
    if not availability:
        return None, set()
    path = "/v2/appAvailabilities/" + availability["id"] + "/territoryAvailabilities"
    available = {relation(r, "territory") for r in api.list(path, {"include": "territory"})
                 if attrs(r).get("available")}
    return availability, available - {None}


def app_commerce(api, app_id, cfg, gaps, for_review=False):
    """Read back commercial settings that require an account operator to change."""
    base = "/v1/apps/" + app_id
    territory_count = None
    desired = cfg.get("availability")
    if desired or for_review:
        try:
            availability, available = app_availability(api, app_id)
        except ApiError as exc:
            if exc.status != 403 or not for_review:
                raise
        else:
            territory_count = len(available)
            availability_path = "App Store Connect > Pricing and Availability > App Availability."
            if desired and (available != set(desired["territories"]) or not availability
                            or attrs(availability).get("availableInNewTerritories") != desired["availableInNewTerritories"]):
                gaps.append("Set the declared app territories in " + availability_path)
            elif for_review and not available:
                gaps.append("Select at least one app territory in " + availability_path)
    if cfg.get("price"):
        price = cfg["price"]
        territory = price["baseTerritory"]
        schedule = api.get(base + "/appPriceSchedule", optional=True)
        if schedule:
            path = "/v1/appPriceSchedules/" + schedule["id"]
            region = api.get(path + "/baseTerritory", optional=True)
            prices = api.list(path + "/manualPrices", {"filter[territory]": territory, "include": "appPricePoint"})
            for row in active_prices(prices):
                point_id = relation(row, "appPricePoint")
                if region and region["id"] == territory and point_id:
                    point = api.get("/v3/appPricePoints/" + point_id)
                    if Decimal(attrs(point)["customerPrice"]) == Decimal(str(price["customerPrice"])):
                        return territory_count
        gaps.append("Set the declared base territory and app price in App Store Connect > Pricing and Availability > App Pricing.")
    return territory_count


def commercial(api, row, spec, write, gaps):
    base = "/v2/inAppPurchases/" + row["id"]
    product_id = spec["productId"]
    availability = api.get(base + "/inAppPurchaseAvailability", optional=True)
    desired = spec.get("availability")
    if desired and not availability and write and attrs(row).get("state") == "MISSING_METADATA":
        availability = api.create("/v1/inAppPurchaseAvailabilities", "inAppPurchaseAvailabilities",
                                  {"availableInNewTerritories": desired["availableInNewTerritories"]},
                                  {"inAppPurchase": ref("inAppPurchases", row["id"]),
                                   "availableTerritories": {"data": [{"type": "territories", "id": v}
                                                                      for v in desired["territories"]]}})
    if availability:
        territories = api.list("/v1/inAppPurchaseAvailabilities/" + availability["id"] + "/availableTerritories")
        if not territories or (desired and ({r["id"] for r in territories} != set(desired["territories"])
                                            or changed(availability, {"availableInNewTerritories": desired["availableInNewTerritories"]}))):
            gaps.append(f"{product_id}: review the configured territories under Availability in App Store Connect.")
    else:
        gaps.append(f"{product_id}: choose Availability in App Store Connect or provide initial availability.")

    schedule = api.get(base + "/iapPriceSchedule", optional=True)
    price = spec.get("price")
    if price:
        territory = price["baseTerritory"]
        points = api.list(base + "/pricePoints", {"filter[territory]": territory})
        price_value = Decimal(str(price["customerPrice"]))
        point = first([r for r in points if Decimal(attrs(r)["customerPrice"]) == price_value], product_id + " price point")
        if not point:
            gaps.append(f"{product_id}: the declared amount does not match an Apple price point in {territory}.")
            return
        if not schedule and write and attrs(row).get("state") == "MISSING_METADATA":
            inline_id = "${initial}"
            payload = body("inAppPurchasePriceSchedules", relationships={
                "inAppPurchase": ref("inAppPurchases", row["id"]), "baseTerritory": ref("territories", territory),
                "manualPrices": {"data": [{"type": "inAppPurchasePrices", "id": inline_id}]}})
            payload["included"] = [body("inAppPurchasePrices", {"startDate": None},
                                        {"inAppPurchasePricePoint": ref("inAppPurchasePricePoints", point["id"]),
                                         "inAppPurchaseV2": ref("inAppPurchases", row["id"])}, inline_id)["data"]]
            schedule = api.request("POST", "/v1/inAppPurchasePriceSchedules", payload)["data"]
        if schedule:
            schedule_path = "/v1/inAppPurchasePriceSchedules/" + schedule["id"]
            base_region = api.get(schedule_path + "/baseTerritory", optional=True)
            prices = api.list(schedule_path + "/manualPrices", {"filter[territory]": territory,
                                                                "include": "inAppPurchasePricePoint"})
            active = active_prices(prices)
            if (not base_region or base_region["id"] != territory
                    or not any(relation(r, "inAppPurchasePricePoint") == point["id"] for r in active)):
                gaps.append(f"{product_id}: reconcile the existing price schedule with the manifest in App Store Connect.")
    if not schedule:
        gaps.append(f"{product_id}: set the initial price in App Store Connect or provide price in the manifest.")


def localized_values(p):
    return {locale: {k: values[k] for k in ("name", "description") if values.get(k)}
            for locale, values in p.get("locales", {}).items()}


def sync_purchases(api, app_id, specs, media, write, gaps, sync_row):
    pending = []
    states = {}
    if not specs:
        return pending, [], states
    existing = api.list("/v1/apps/" + app_id + "/inAppPurchasesV2")
    approved_types = {attrs(r).get("inAppPurchaseType") for r in existing if attrs(r).get("state") in APPROVED}
    pending_types = set()
    for spec in specs:
        pid = spec["productId"]
        if spec.get("type") not in TYPES:
            gaps.append(f"{pid}: configure this subscription type and its review image in App Store Connect > Monetization > Subscriptions.")
            continue
        row = first([r for r in existing if attrs(r).get("productId") == pid], pid)
        mutable = {"name": spec["referenceName"]}
        if spec.get("reviewNotes"):
            mutable["reviewNote"] = spec["reviewNotes"]
        if row and attrs(row).get("inAppPurchaseType") != spec["type"]:
            gaps.append(f"{pid}: existing purchase type differs. Apple product IDs and types are immutable.")
            continue
        if not row and write:
            row = api.create("/v2/inAppPurchases", "inAppPurchases",
                             {**mutable, "productId": pid, "inAppPurchaseType": spec["type"]},
                             {"app": ref("apps", app_id)})
        if not row:
            gaps.append(f"Missing Apple purchase {pid}")
            continue
        if changed(row, mutable):
            if write:
                row = api.update("/v2/inAppPurchases", row, changed(row, mutable))
            else:
                gaps.append(f"{pid}: purchase reference name or review notes differ.")
        wanted = localized_values(spec)
        versions = api.list("/v2/inAppPurchases/" + row["id"] + "/versions")
        approved = [r for r in versions if attrs(r).get("state") in APPROVED]
        if approved:
            approved_types.add(spec["type"])
        active = [r for r in versions if attrs(r).get("state") in {DRAFT, "READY_FOR_REVIEW", "WAITING_FOR_REVIEW", "IN_REVIEW"}]
        version = first(active, pid + " active version")
        if not version:
            version = first(approved, pid + " approved version")
        locales = api.list("/v1/inAppPurchaseVersions/" + version["id"] + "/localizations") if version else []
        by_locale = {attrs(r)["locale"]: r for r in locales}
        mismatch = any(not by_locale.get(k) or changed(by_locale[k], v) for k, v in wanted.items())
        if write and (not version or (mismatch and attrs(version).get("state") in APPROVED)):
            version = api.create("/v1/inAppPurchaseVersions", "inAppPurchaseVersions",
                                 relationships={"inAppPurchase": ref("inAppPurchases", row["id"])})
            # New versions can inherit localizations from their predecessor.
            locales = api.list("/v1/inAppPurchaseVersions/" + version["id"] + "/localizations")
            by_locale = {attrs(r)["locale"]: r for r in locales}
        if version:
            state = attrs(version).get("state")
            states[pid] = {"id": row["id"], "catalogState": attrs(row).get("state"),
                           "versionId": version["id"], "versionState": state}
            if state in (DRAFT, "READY_FOR_REVIEW"):
                pending.append(version["id"])
                pending_types.add(spec["type"])
            if not by_locale and not wanted:
                gaps.append(f"{pid}: add a localized product name and description.")
            for locale, desired in wanted.items():
                existing_locale = by_locale.get(locale)
                merged = {**(attrs(existing_locale) if existing_locale else {}), **desired}
                if not merged.get("name") or not merged.get("description"):
                    gaps.append(f"{pid} {locale}: add the localized product name and description.")
                    continue
                sync_row(api, "/v2/inAppPurchaseLocalizations", "inAppPurchaseLocalizations", existing_locale,
                         desired, {"locale": locale}, {"version": ref("inAppPurchaseVersions", version["id"])},
                         write and state == DRAFT, gaps, pid + " " + locale)
        else:
            gaps.append(f"{pid}: missing purchase metadata version.")
        if spec.get("reviewScreenshot"):
            media.review(row, spec["reviewScreenshot"])
        else:
            screenshot = api.get("/v2/inAppPurchases/" + row["id"] + "/appStoreReviewScreenshot", optional=True)
            if not screenshot or attrs(screenshot).get("assetDeliveryState", {}).get("state") != "COMPLETE":
                gaps.append(f"{pid}: supply a reviewScreenshot showing this purchase in the app.")
        commercial(api, row, spec, write, gaps)
    return pending, sorted(pending_types - approved_types), states
