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
    action = merchant_actions.shoplazza(raw, product, selected)
    return shop, ids, selected["id"], selected["sku"], name, facts.minor, action.binding


def compare(url, variant, merchant, tenant):
    target = urlsplit(url)
    if (not target.hostname or url != "https://" + target.hostname + target.path
            or target.hostname.endswith(".myshoplaza.com") or not storefront_links.shared_product_path(target.path)
            or max(len(merchant), len(tenant)) > HTML_LIMIT):
        raise ValueError("invalid input")
    first = _selection(url, variant, merchant)
    tenant_url = "https://" + first[0]["slug"] + ".myshoplaza.com" + target.path
    if first != _selection(tenant_url, variant, tenant):
        raise ValueError("store or product mismatch")
    return {"merchant": target.hostname, "tenant": urlsplit(tenant_url).hostname, "candidate": first[0],
            "merchant_sha256": sha256(merchant).hexdigest(), "tenant_sha256": sha256(tenant).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("variant")
    parser.add_argument("merchant", type=Path)
    parser.add_argument("tenant", type=Path)
    args = parser.parse_args()
    try:
        with args.merchant.open("rb") as one, args.tenant.open("rb") as two:
            print(json.dumps(compare(args.url, args.variant, one.read(HTML_LIMIT + 1), two.read(HTML_LIMIT + 1))))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        raise SystemExit("Unverified store or item") from None


if __name__ == "__main__":
    main()
