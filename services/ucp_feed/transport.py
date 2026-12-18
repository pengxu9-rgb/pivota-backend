"""Pinned HTTPS for UCP bulk snapshots. Only the discovered list receives agent headers."""

import asyncio
import hashlib
import json
import ssl
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpcore

from services import pinned_fetch
from services import ucp_request_signing as signing


class FeedError(Exception):
    """A short error code safe for job logs. Never include signed URLs or response bodies."""


class RetryLater(FeedError):
    def __init__(self, seconds):
        super().__init__("retry_later")
        self.seconds = seconds


def retry_seconds(value):
    try:
        if value.isdigit():
            return int(value)
        return max(
            1,
            int(
                (
                    parsedate_to_datetime(value) - datetime.now(timezone.utc)
                ).total_seconds()
            )
            + 1,
        )
    except (OverflowError, TypeError, ValueError):
        return 300


def checked(url, allowed):
    host, target = pinned_fetch.check_url(url, refuse_prod_targets=False)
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


@asynccontextmanager
async def fetch(url, *, hosts, headers=None, limit=8 << 20):
    """Raw bytes, one DNS resolution, no redirects, proxy, cookie jar or automatic decoding."""
    host, target = checked(url, hosts)
    async with asyncio.timeout(180):
        addresses = await pinned_fetch.resolve_public_addresses(host)
        wire = httpcore.URL(
            scheme=b"https",
            host=addresses[0].encode(),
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
        with tempfile.SpooledTemporaryFile(max_size=4 << 20) as body:
            async with (
                httpcore.AsyncConnectionPool(
                    ssl_context=ssl.create_default_context(), retries=0
                ) as pool,
                pool.stream(
                    "GET", wire, headers=fields, extensions=options
                ) as response,
            ):
                meta = {k.lower(): v.decode("latin1") for k, v in response.headers}
                if response.status != 200 and b"retry-after" in meta:
                    raise RetryLater(retry_seconds(meta[b"retry-after"]))
                if (
                    response.status == 304
                    and headers
                    and ("if-none-match" in headers or "if-modified-since" in headers)
                ):
                    yield Download(body, b"", unchanged=True)
                    return
                if response.status != 200:
                    raise FeedError(f"http_{response.status}")
                if meta.get(b"content-encoding", "identity").lower() not in (
                    "identity",
                    "gzip",
                ):
                    raise FeedError("unsupported_encoding")
                if int(meta.get(b"content-length", 0)) > limit:
                    raise FeedError("file_too_large")
                sha = hashlib.sha256()
                async for chunk in response.aiter_stream():
                    if body.tell() + len(chunk) > limit:
                        raise FeedError("file_too_large")
                    body.write(chunk)
                    sha.update(chunk)
            body.seek(0)
            yield Download(
                body,
                sha.digest(),
                meta.get(b"etag", ""),
                meta.get(b"last-modified", ""),
            )
