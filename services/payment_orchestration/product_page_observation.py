"""Single-response browsing evidence. Never used by purchase price verification."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import email.utils
import logging
import re
import time
import zlib

import httpx

from services import pinned_fetch
from services.seller_admission.domain import seller_registrable_domain
from services.payment_orchestration import store_fetch_budget
from services.payment_orchestration.pinned_store_transport import _PinnedTransport
from services.payment_orchestration.storefront_contract import HTML_LIMIT, VerificationError, uncached, without_key

# A CDN can serve an older representation even on an uncached request.
# Report its age explicitly. Never reuse the body, validators or cookies.
MAX_AGE = 3600
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Observation:
    body: bytes
    currency: str | None
    cached_at: int | None


def _currency_cookie(field, host, path, now, age):
    """Consume only a single applicable USD signal. Never retain or send cookies."""
    pair, *attributes = field.split(";")
    name, _, value = pair.partition("=")
    if name.strip().lower() != "currency":
        return None
    invalid = VerificationError("price_unverified")
    if name.strip() != "currency" or value != "USD":
        raise invalid
    attrs = {}
    for raw in attributes:
        key, _, val = raw.strip().partition("=")
        key = key.lower()
        if key in attrs or key != key.strip() or "," in val and key != "expires":
            raise invalid
        attrs[key] = val
    if "domain" in attrs:
        domain = attrs["domain"].lower().removeprefix(".")
        if not host or not domain or (domain != host and
                (not host.endswith("." + domain) or not seller_registrable_domain(domain)
                 or seller_registrable_domain(domain) != seller_registrable_domain(host))):
            raise invalid
    if "path" in attrs:
        scope = attrs["path"]
        if not scope.startswith("/") or not path or not (
                path == scope or path.startswith(scope if scope.endswith("/") else scope + "/")):
            raise invalid
    if "max-age" in attrs:
        ttl = attrs["max-age"]
        if not re.fullmatch(r"[0-9]{1,12}", ttl) or int(ttl) <= age:
            raise invalid
    if "expires" in attrs:
        try:
            expiry = email.utils.parsedate_to_datetime(attrs["expires"])
            if expiry.tzinfo is None or expiry.timestamp() <= now:
                raise invalid
        except (TypeError, ValueError, OverflowError, OSError):
            raise invalid from None
    return value


def _metadata(headers, now, host=None, path=None):
    dates = headers.get_list("date")
    ages = headers.get_list("age")
    if len(dates) != 1 or len(ages) > 1 or (ages and not re.fullmatch(r"[0-9]{1,10}", ages[0])):
        raise VerificationError("store_response_invalid")
    try:
        date = email.utils.parsedate_to_datetime(dates[0])
        if date.tzinfo is None or date.timestamp() > now + 2:
            raise ValueError()
    except (TypeError, ValueError, OverflowError, OSError):
        raise VerificationError("store_response_invalid") from None
    # Date and Age can describe the same elapsed time, or a proxy can reset Date.
    cache_age = int(ages[0]) if ages else 0
    age = max(cache_age, now - int(date.timestamp()))
    if age > MAX_AGE or "*" in headers.get("vary", ""):
        raise VerificationError("store_response_stale")
    # Only the ISO currency is consumed. A dollar sign alone cannot establish USD.
    currencies = []
    for field in headers.get_list("set-cookie"):
        value = _currency_cookie(field, host, path, now, age)
        if value is not None:
            currencies.append(value)
    if currencies and currencies != ["USD"]:
        raise VerificationError("price_unverified")
    return ("USD" if currencies else None), (now - age if age > 15 or cache_age else None)


async def _body(response):
    """Some CDNs return gzip despite identity. Bound both sides of a single stream."""
    encoding = response.headers.get("content-encoding", "identity").lower()
    if encoding not in ("identity", "gzip"):
        raise VerificationError("store_response_invalid")
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    body = bytearray()
    received = 0
    async for chunk in response.aiter_raw(chunk_size=8192):
        received += len(chunk)
        if received > HTML_LIMIT:
            raise VerificationError("store_response_too_large")
        if decoder:
            try:
                chunk = decoder.decompress(chunk, HTML_LIMIT + 1 - len(body))
            except zlib.error:
                raise VerificationError("store_response_invalid") from None
        if len(body) + len(chunk) > HTML_LIMIT:
            raise VerificationError("store_response_too_large")
        body.extend(chunk)
    if decoder and (not decoder.eof or decoder.unused_data or decoder.unconsumed_tail):
        raise VerificationError("store_response_invalid")
    return bytes(body)


async def read_html(host, path):
    """Bounded GET inside product_read's seven seconds, including slow HTML origins.

    A page too old to show gets one more metered GET, under a key no cache holds. The same age limit decides."""
    try:
        return await _fetch(host, path, path)
    except VerificationError as exc:
        if exc.code != "store_response_stale":
            raise
    key = uncached()
    try:
        page = await _fetch(host, path, path + key)
    except VerificationError as exc:
        if exc.code != "store_response_invalid":
            raise
        raise VerificationError("store_response_stale") from None
    return replace(page, body=without_key(page.body, key))


async def _fetch(host, path, target):
    async def fetch(answered):
        addresses = await pinned_fetch.resolve_public_addresses(host)
        refused = pinned_fetch.refused_lb_ip_digests()
        if refused:
            await asyncio.to_thread(pinned_fetch._check_digests, addresses, refused)
        headers = {"Accept": "text/html", "Accept-Encoding": "identity",
                   "Cache-Control": "no-cache", "User-Agent": "PivotaAgent/1.0"}
        async with httpx.AsyncClient(transport=_PinnedTransport({host: addresses}), timeout=4,
                                     follow_redirects=False, trust_env=False) as client:
            async with client.stream("GET", f"https://{host}{target}", headers=headers) as response:
                answered()
                h = response.headers
                stage = "status"
                try:
                    if response.status_code != 200:
                        raise VerificationError("store_response_invalid")
                    stage = "media_type"
                    if (len(h.get_list("content-type")) != 1
                            or h.get("content-type", "").split(";")[0].strip().lower() != "text/html"):
                        raise VerificationError("store_response_invalid")
                    stage = "metadata"
                    currency, cached_at = _metadata(h, int(time.time()), host, path)
                    stage = "body"
                    return Observation(await _body(response), currency, cached_at)
                except VerificationError as exc:
                    # WARNING: production drops this logger's INFO. Never an address or a word of the answer.
                    logger.warning("agent_purchases: read_page stage=%s status=%d reason=%s",
                                   stage, response.status_code, exc.code)
                    raise

    return await store_fetch_budget.metered(host, fetch, 4.5)
