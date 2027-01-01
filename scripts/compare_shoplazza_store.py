"""Offline corroboration of a blank-vendor SKU on a custom domain and its Shoplazza tenant.

Both files must be independently sourced public product captures for the same path.
This checks consistency only. It neither fetches pages nor enrolls stores.
"""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import urlsplit

from services.payment_orchestration import merchant_actions, merchant_controls, shoplazza_identity, storefront_links
from services.payment_orchestration.storefront_contract import HTML_LIMIT


def _selection(url, variant, raw):
    page = storefront_links._Discovery(url, variant)
    page.feed(raw.decode("utf-8"))
    page.close()
    reader, facts, name, ids = merchant_controls.selected_item(raw, page, variant)
    if not reader.extended.uuid or facts.brands:
        raise ValueError("not a blank-vendor item")
    (product, selected), = reader.extended.data
    shop = shoplazza_identity.candidate(raw, urlsplit(url).hostname, product, selected)
    action = merchant_actions.shoplazza(raw, product, selected, store=shop)
    return shop, ids, selected["id"], selected["sku"], name, facts.minor, action.binding


def _compare(url, variant, merchant, tenant):
    target = urlsplit(url)
    if (not target.hostname or url != "https://" + target.hostname + target.path
            or target.hostname.endswith(".myshoplaza.com") or not storefront_links.shared_product_path(target.path)
            or max(len(merchant), len(tenant)) > HTML_LIMIT):
        raise ValueError("invalid input")
    first = _selection(url, variant, merchant)
    tenant_url = "https://" + first[0]["slug"] + ".myshoplaza.com" + target.path
    if first != _selection(tenant_url, variant, tenant):
        raise ValueError("store or product mismatch")
    parent, _sku = first[1]
    return parent, {
        "merchant": target.hostname, "tenant": urlsplit(tenant_url).hostname, "candidate": first[0],
        "merchant_sha256": sha256(merchant).hexdigest(), "tenant_sha256": sha256(tenant).hexdigest(),
    }


def compare(url, variant, merchant, tenant):
    return _compare(url, variant, merchant, tenant)[1]


def compare_store(pairs):
    """Require independent product parents, paths and selections under one identity."""
    identity = None
    products = []
    parents, paths, variants = set(), set(), set()
    for url, variant, merchant, tenant in pairs:
        parent, result = _compare(url, variant, merchant, tenant)
        store = {key: result[key] for key in ("merchant", "tenant", "candidate")}
        if identity is None:
            identity = store
        path = urlsplit(url).path
        if identity != store or parent in parents or path in paths or variant in variants:
            raise ValueError("inconsistent store or repeated product")
        parents.add(parent)
        paths.add(path)
        variants.add(variant)
        products.append({"url": url, "product_id": parent, "variant_id": variant,
                         "merchant_sha256": result["merchant_sha256"], "tenant_sha256": result["tenant_sha256"]})
    if len(products) < 2:
        raise ValueError("additional product required")
    return {**identity, "products": products}


def _capture(path):
    with Path(path).open("rb") as source:
        return source.read(HTML_LIMIT + 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("variant")
    parser.add_argument("merchant", type=Path)
    parser.add_argument("tenant", type=Path)
    parser.add_argument("--also", nargs=4, action="append", metavar=("URL", "UUID", "MERCHANT", "TENANT"),
                        help="require a distinct product from the same store (repeatable)")
    args = parser.parse_args()
    try:
        inputs = [(args.url, args.variant, args.merchant, args.tenant), *(args.also or [])]
        pairs = ((url, variant, _capture(one), _capture(two)) for url, variant, one, two in inputs)
        print(json.dumps(compare_store(pairs) if args.also else compare(*next(pairs))))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        raise SystemExit("Unverified store or item") from None


if __name__ == "__main__":
    main()
