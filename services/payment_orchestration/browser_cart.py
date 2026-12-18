"""Private browser service contract. No browser state, payment or contact data on this hop."""
from __future__ import annotations

from dataclasses import dataclass
import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time

import httpx

from services import pinned_fetch
from services.payment_orchestration.storefront_contract import native_id, unique_pairs, valid_item_id

PORTABLE = "browserlink"
PARTNER = "browsersession"
STRATEGIES = (PORTABLE, PARTNER)


@dataclass(frozen=True, repr=False)
class Session:
    url: str
    receipt: str


def strategy():
    mode = os.getenv("AGENPAZ_BROWSER_CART_MODE")
    if mode == "portable":
        return PORTABLE
    if mode == "partner" and os.getenv("AGENPAZ_PARTNER_SESSION_VERIFIED") == "1":
        return PARTNER
    return None


def _config(action):
    origin = os.environ["AGENPAZ_BROWSER_ORIGIN"]
    if not re.fullmatch(r"https://(?:[a-z0-9][a-z0-9-]*[.])+[a-z]{2,63}", origin):
        raise ValueError()
    # Discovery shares the read-only credential. The actual operation is still
    # bound into the signature, so a discovery can never authorize an open.
    credential = "inspect" if action == "discover" else action
    key = os.environ["AGENPAZ_BROWSER_" + credential.upper() + "_KEY"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{43,128}", key):
        raise ValueError()
    if action == "open" and key == os.environ.get("AGENPAZ_BROWSER_INSPECT_KEY"):
        raise ValueError()
    return origin, key.encode()


async def _call(action, body):
    origin, key = _config(action)
    addresses = await pinned_fetch.resolve_public_addresses(body["host"])
    refused = pinned_fetch.refused_lb_ip_digests()
    if refused:
        await asyncio.to_thread(pinned_fetch._check_digests, addresses, refused)
    # Verify every DNS answer before selecting the public IPv4 transport.
    addresses = [a for a in addresses if ":" not in a][:32]
    if not addresses:
        raise ValueError()
    nonce = secrets.token_hex(16)
    data = json.dumps(dict(body, at=int(time.time()), nonce=nonce, pins=addresses),
                      ensure_ascii=True, separators=(",", ":")).encode()
    signature = hmac.digest(key, action.encode() + b"\n" + data, "sha256").hex()
    async with httpx.AsyncClient(timeout=2.8 if action in ("discover", "inspect") else 5.5,
                                 follow_redirects=False, trust_env=False) as client:
        async with client.stream("POST", origin + "/v1/" + action, content=data, headers={
                "Content-Type": "application/json", "Accept-Encoding": "identity",
                "X-Cart-Signature": signature}) as response:
            if (response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity"
                    or response.headers.get("Content-Type", "").split(";")[0] != "application/json"):
                raise ValueError()
            raw = bytearray()
            async for part in response.aiter_bytes():
                if len(raw) + len(part) > 8192:
                    raise ValueError()
                raw.extend(part)
            result = json.loads(raw, object_pairs_hook=unique_pairs)
            if not isinstance(result, dict) or result.pop("nonce", None) != nonce:
                raise ValueError()
            return result


async def discover_product(host, path, *, api_absent=False):
    """Get a single candidate ID only. Always inspect the exact selection separately."""
    from services.payment_orchestration import storefront_links as links, store_fetch_budget

    platform = strategy()
    if (not platform or not links.product_page(path)
            or ("/products/" in path.lower() and (api_absent is not True or not links.shared_product_path(path)))):
        raise ValueError()

    async def read(answered):
        candidate = await _call("discover", dict(host=host, path=path, strategy=platform))
        answered()
        return candidate

    result = await store_fetch_budget.metered(host, read, 3)
    if not isinstance(result, dict) or set(result) != {"variant"} or not valid_item_id(result["variant"]):
        raise ValueError()
    return result["variant"]


async def inspect_product(host, path, variant, *, timeout=3, api_absent=False):
    from services.payment_orchestration import storefront_links as links

    platform = strategy()
    if not platform or not links.product_page(path):
        raise ValueError()
    if not native_id(variant) and (not links.page_id(path, variant)
                                   or ("/products/" in path.lower() and api_absent is not True)):
        raise ValueError()
    # The browser service reads the store page for us: one request from the shared outbound budget, charged before
    # the read's own timeout. A browser answer means the store was reached (the service read its page).
    from services.payment_orchestration import store_fetch_budget

    async def read(answered):
        proof = await _call("inspect", dict(host=host, path=path, variant=variant, strategy=platform))
        answered()
        return proof

    proof = await store_fetch_budget.metered(host, read, timeout)
    if (set(proof) != {"name", "brand", "unit", "control", "variant", "currency", "quantity", "observed"}
            or proof["variant"] != variant or proof["currency"] != "USD"
            or type(proof["quantity"]) is not int or proof["quantity"] != 1
            or type(proof["unit"]) is not int or type(proof["observed"]) is not int
            or not re.fullmatch("[a-f0-9]{64}", proof["control"])):
        raise ValueError()
    return (platform, proof["name"], proof["brand"], proof["unit"], variant, proof["control"]), proof["observed"]


async def open_cart(req, item):
    from services.payment_orchestration import storefront_links as links

    platform = item["store_id"].split(".", 1)[0]
    path = item["handle"]
    if (platform != strategy() or not links.product_page(path)
            or not (native_id(item["variant_id"]) or links.page_id(path, item["variant_id"]))
            or item["product_id"] != item["variant_id"]
            or req.anchor != f"https://{req.host}{path}"):
        raise ValueError()
    # Only a hash of the setup idempotency key is needed to bind the partner's session.
    binding = hashlib.sha256(f"pvt-{req.purchase}-checkout".encode()).hexdigest()
    result = await _call("open", dict(host=req.host, path=path, strategy=platform, variant=item["variant_id"],
                                      unit=item["unit_minor"], store=item["store_id"], binding=binding))
    url = result["url"]
    origin = re.escape("https://" + req.host)
    opaque = r"/checkouts?(?:/|[?](?:session|key|token)=)[A-Za-z0-9_-]{12,256}"
    if platform == PORTABLE:
        if set(result) != {"url"} or not re.fullmatch(origin + opaque, url):
            raise ValueError()
        return url
    if (platform != PARTNER or set(result) != {"url", "receipt"}
            or not re.fullmatch(origin + "(?:" + opaque + "|/checkout/?)", url)
            or not re.fullmatch(r"gc(?:-[a-f0-9]{8}){4}", result["receipt"])):
        raise ValueError()
    return Session(url, result["receipt"])
