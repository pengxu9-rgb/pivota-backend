"""Replay pinned US product and optional UCP lookup captures. Never make store requests.

Run python -m scripts.replay_agenpaz_compatibility MANIFEST [--expect REPORT].
See docs/agenpaz-ucp-catalog-first.md for the capture contract and limits.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from scripts.agenpaz_native_evidence import inspect_native
from scripts.shopline_market import localized_offer
from services.payment_orchestration import agenpaz_eligibility, ucp_catalog_first as ucp
from services.payment_orchestration.storefront_contract import HTML_LIMIT, native_id, unique_pairs

LIMITS = {"native": HTML_LIMIT, "parent": 512 * 1024, "ucp": 262144, "compat": 262144, "lookup": 1048576}


def _json(raw):
    return json.loads(raw, object_pairs_hook=unique_pairs)


def _protocol(files, url, variant, native):
    # Keep root declarations distinct from what the pinned buyer can actually compare.
    report = {"profile_checkout": "unverified", "ucp_checkout": "unverified", "ucp_catalog": "unverified"}
    try:
        host = urlsplit(url).hostname
        if not host or not agenpaz_eligibility.page_host_ok(host):
            return report
        profile = _json(files["ucp"])["ucp"]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", profile["version"]) and ucp._declares(profile, "checkout"):
            report["profile_checkout"] = "advertised"
        plan = ucp._discovery_plan(host, profile)
        if not plan:
            return report
        target, compat = plan
        route = ucp._negotiated(host, target, _json(files["compat"])["ucp"] if compat else profile)
        if route is None:
            return report
        if route.checkout:
            report["ucp_checkout"] = "advertised"
        # Replay exact ID lookups only. Never guess a variant from a listing.
        if not route.lookup or native.minor is None or "lookup" not in files:
            return report
        tenant = urlsplit(target).hostname
        shopify = tenant.endswith(ucp.SHOPIFY_SUFFIX)
        if ((shopify and not native_id(variant))
                or (tenant == "www.wixapis.com" and not re.fullmatch(ucp.UUID, variant))):
            return report
        key = f"gid://shopify/ProductVariant/{variant}" if shopify else variant
        products = ucp._catalog_products(_json(files["lookup"]), host, url, variant, "lookup", shopify, {"ids": [key]})
        facts = ucp._observations(products, for_comparison=True)
        report["ucp_catalog"] = ucp.comparison(facts, variant, "USD", native.minor)
    except ucp.CATALOG_ERRORS:
        # An absent or malformed optional response never promotes or invalidates native evidence.
        pass
    return report


def replay(manifest: Path):
    results = []
    seen = set()
    rows = _json(manifest.read_bytes())
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty roster")
    for row in rows:
        key, url, variant = row["id"], row["url"], row["variant_id"]
        if not re.fullmatch("[A-Za-z0-9_-]{1,64}", key) or key in seen:
            raise ValueError("Invalid or repeated sample identifier")
        seen.add(key)
        if (row["kind"] not in ("html", "woo_json", "woo_variation", "shopify_graphql")
                or not isinstance(url, str) or not isinstance(variant, str)
                or "native" not in row["sha256"]):
            raise ValueError("Invalid capture manifest")
        files = {}
        for part, digest in row["sha256"].items():
            path = manifest.parent / f"{key}.{part}"
            if part not in LIMITS or path.is_symlink() or not path.is_file():
                raise ValueError("Missing or invalid capture")
            with path.open("rb") as source:
                raw = source.read(LIMITS[part] + 1)
            if len(raw) > LIMITS[part] or sha256(raw).hexdigest() != digest:
                raise ValueError(f"Invalid size or hash for {key}.{part}")
            files[part] = raw
        if ("parent" in files) != (row["kind"] == "woo_variation"):
            raise ValueError("Only a Woo variation requires a parent capture")
        native = inspect_native(row["kind"], url, variant, files["native"], parent=files.get("parent"))
        results.append({"id": key, "native_evidence": native.evidence, "reason": native.reason,
                        **_protocol(files, url, variant, native),
                        "guest_checkout": "unverified", "payment": "unverified"})
        if row["kind"] == "html" and "/en-us/products/" in url:
            observation = localized_offer(url, variant, files["native"])
            if observation:
                results[-1]["shopline_market"] = observation
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--expect", type=Path)
    args = parser.parse_args()
    report = replay(args.manifest)
    if args.expect and report != _json(args.expect.read_bytes()):
        raise SystemExit("Compatibility evidence changed")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
