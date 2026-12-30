"""Pinned HTTPS for UCP bulk snapshots. Only the discovered list or explicitly pinned SHOPLINE API routes receive agent headers.

The request signature is services/ucp_request_signing.py's (UCP_AGENT_SIGNING_* env), unchanged: the backend signs
each approved GET. TLS is services/pinned_fetch's context (certifi roots, TLS 1.2 minimum).
"""

import asyncio
import hashlib
import json
import logging
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpcore

from services import pinned_fetch
from services import ucp_request_signing as signing


logger = logging.getLogger("services.ucp_feed")

#: The longest Retry-After obeyed as given. A longer one is clamped (and logged), so one header cannot park a source.
MAX_RETRY_AFTER = 86400
#: The longest ETag or Last-Modified kept. Either is sent back verbatim, so it must be visible ASCII.
MAX_VALIDATOR = 512


class FeedError(Exception):
    """A short error code safe for job logs. Never include signed URLs or response bodies."""


class RetryLater(FeedError):
    def __init__(self, seconds):
        super().__init__("retry_later")
        self.seconds = seconds


def retry_seconds(value):
    """Seconds to wait from a Retry-After value (delta-seconds or an HTTP date), at least 1 and at most a day."""
    value = value.strip()
    try:
        if value.isdigit():
            seconds = int(value)
        else:
            seconds = (
                int(
                    (
                        parsedate_to_datetime(value) - datetime.now(timezone.utc)
                    ).total_seconds()
                )
                + 1
            )
    except (OverflowError, TypeError, ValueError):
        return 300
    if seconds > MAX_RETRY_AFTER:
        logger.warning(
            json.dumps({"code": "retry_after_capped", "seconds": MAX_RETRY_AFTER})
        )
        return MAX_RETRY_AFTER
    return max(1, seconds)


def clean_validator(value):
    """An ETag or Last-Modified worth saving: 1-512 visible ASCII characters (spaces inside), else ''."""
    if (
        isinstance(value, str)
        and 0 < len(value) <= MAX_VALIDATOR
        and value == value.strip()
        and all(0x20 <= ord(c) <= 0x7E for c in value)
    ):
        return value
    if value:
        logger.warning(json.dumps({"code": "validator_dropped"}))
    return ""


def checked(url, allowed):
    try:
        host, target = pinned_fetch.check_url(url, refuse_prod_targets=False)
    except pinned_fetch.PinnedFetchRefused:
        raise FeedError("url_refused") from None
    if "#" in url or host not in allowed:
        raise FeedError("url_outside_feed_contract")
    return host, target


def agent_headers(endpoint, profile, *, published):
    host, target = checked(endpoint, {urlsplit(endpoint).hostname})
    authority, path, query = signing.wire_components(endpoint)
    if host != authority or target != path + (query or ""):
        raise FeedError("ambiguous_request_target")
    loaded = signing.load_signing_key()
    if not loaded or not signing.published_key_matches(*loaded):
        raise FeedError("missing_or_mismatched_agent_key")
    key, kid = loaded
    keys = published.get("signing_keys")
    if (
        published["ucp"].get("profile_url") != profile
        or not isinstance(keys, list)
        or published.get("keys") != keys
        or any("d" in k for k in keys)
        or sum(k.get("kid") == kid for k in keys) != 1
        or not signing.published_key_matches(key, kid, json.dumps(keys))
    ):
        raise FeedError("public_profile_mismatch")
    return signing.signed_request_headers(
        method="GET",
        url=endpoint,
        body=None,
        profile_url=profile,
        idempotency_key=None,
        key=key,
        keyid=kid,
    )


@dataclass
class Download:
    body: object
    digest: bytes
    etag: str = ""
    modified: str = ""
    unchanged: bool = False
    size: int = 0
    retry_after: int = 0  # a Retry-After that came with a 304: the next poll waits at least this long
    content_digest: str | None = None
    length_verified: bool = False


#: Every httpcore failure (the library has no common base). Each becomes FeedError("transport_<name>").
TRANSPORT_ERRORS = (
    httpcore.NetworkError,
    httpcore.ProtocolError,
    httpcore.TimeoutException,
    httpcore.ProxyError,
    httpcore.UnsupportedProtocol,
    httpcore.ConnectionNotAvailable,
)
#: Failures to CONNECT, before any byte of a response: the next resolved address is tried.
CONNECT_ERRORS = (httpcore.ConnectError, httpcore.ConnectTimeout)


def transport_code(error):
    name = type(error).__name__
    return "transport_" + "".join("_" + c.lower() if c.isupper() else c for c in name).lstrip("_")


@asynccontextmanager
async def fetch(url, *, hosts, headers=None, limit=8 << 20):
    """Raw bytes, one DNS resolution, no redirects, proxy, cookie jar or automatic decoding.

    The deadline covers the download only: the caller reads the spooled bytes after it, outside the timeout."""
    host, target = checked(url, hosts)
    body = tempfile.SpooledTemporaryFile(max_size=4 << 20)
    try:
        try:
            async with asyncio.timeout(180):
                download = await _download(host, target, body, headers, limit)
        except TRANSPORT_ERRORS as error:
            raise FeedError(transport_code(error)) from None
        except TimeoutError:
            raise FeedError("transport_timeout") from None
        yield download
    finally:
        body.close()


async def _download(host, target, body, headers, limit):
    """Every checked address in the resolver's order; only a failure to connect moves on to the next."""
    try:
        addresses = await pinned_fetch.resolve_public_addresses(host)
    except pinned_fetch.PinnedFetchRefused:
        raise FeedError("address_refused") from None
    for i, address in enumerate(addresses):
        try:
            return await _download_from(address, host, target, body, headers, limit)
        except CONNECT_ERRORS:
            if i == len(addresses) - 1:
                raise


async def _download_from(address, host, target, body, headers, limit):
    wire = httpcore.URL(
        scheme=b"https",
        host=address.encode(),
        port=443,
        target=target.encode(),
    )
    fields = [
        (b"Host", host.encode()),
        (b"Accept-Encoding", b"identity"),
        (b"User-Agent", b"Pivota-Feed/1"),
    ]
    fields.extend(
        (k.encode("ascii"), v.encode("ascii")) for k, v in (headers or {}).items()
    )
    options = {
        "sni_hostname": host,
        "timeout": {"connect": 8, "read": 30, "write": 10, "pool": 10},
    }
    async with (
        httpcore.AsyncConnectionPool(
            ssl_context=pinned_fetch._ssl_context(), retries=0
        ) as pool,
        pool.stream("GET", wire, headers=fields, extensions=options) as response,
    ):
        meta = {k.lower(): v.decode("latin1") for k, v in response.headers}
        if (
            response.status == 304
            and headers
            and ("if-none-match" in headers or "if-modified-since" in headers)
        ):
            wait = retry_seconds(meta[b"retry-after"]) if b"retry-after" in meta else 0
            return Download(body, b"", unchanged=True, retry_after=wait)
        if response.status != 200 and b"retry-after" in meta:
            raise RetryLater(retry_seconds(meta[b"retry-after"]))
        if response.status != 200:
            raise FeedError(f"http_{response.status}")
        if b"content-range" in meta:
            raise FeedError("partial_content")
        if meta.get(b"content-encoding", "identity").lower() not in (
            "identity",
            "gzip",
        ):
            raise FeedError("unsupported_encoding")
        declared = meta.get(b"content-length", "0").strip()
        if not declared.isdigit() or int(declared) > limit:
            raise FeedError("file_too_large")
        sha = hashlib.sha256()
        async for chunk in response.aiter_stream():
            if body.tell() + len(chunk) > limit:
                raise FeedError("file_too_large")
            body.write(chunk)
            sha.update(chunk)
    size = body.tell()
    if b"content-length" in meta and int(declared) != size:
        raise FeedError("incomplete_download")
    body.seek(0)
    return Download(
        body,
        sha.digest(),
        clean_validator(meta.get(b"etag", "")),
        clean_validator(meta.get(b"last-modified", "")),
        size=size,
        content_digest=meta.get(b"content-digest"),
        length_verified=b"content-length" in meta,
    )
