"""The Shop sign-in of the Shop Pay rail (ADR-036 D4): from a purchase waiting for the buyer's Shop login to the
buyer-linked token, sealed on its row.

THE CHAIN, as Shopify's "Create a buyer-linked token" page gives it (read 2026-12-11), all server side, with the
Dev Dashboard client's id and secret ("Public clients can't complete this flow safely"):

  0. `begin`: a signed, 10-minute `state` naming the purchase, the agent and a HASH of a fresh binding nonce; a PKCE
     verifier DERIVED from the state key and the state's nonce (so nothing is stored for it); the authorize URL at
     the `authorization_endpoint` Shop's own metadata names (https://accounts.shop.app only). The page opens it.
  1. `finish`, given back `code`, `state` and the binding nonce (the gateway keeps that nonce for the browser that
     started the login, so a login link sent to someone else cannot land on this purchase):
     a. the store's authorization server: the store's `/.well-known/oauth-protected-resource` (RFC 9728), its first
        `authorization_servers` entry, which must be https on an allowed issuer host (`shopify.com`), then that
        issuer's RFC 8414 metadata, whose `token_endpoint` must be on the same host. Done FIRST, so a store that
        cannot take a buyer-linked token costs no Shop call.
     b. code -> Shop access token, at Shop's `token_endpoint` (authorization_code, client_secret_post, PKCE).
     c. Shop access token -> a single-use 60-second grant for THIS store (RFC 8693, audience = the store's domain).
     d. grant -> the buyer-linked token, at the store's token endpoint (RFC 7523 jwt-bearer).
     e. the token, sealed (utils/token_cipher, bound to the row and its owner), written ONCE on the row
        (db/shop_pay_rail_ledger.record_buyer_token). The Shop access token and the grant live only in this call.

WHAT THIS MODULE NEVER DOES: move the purchase's state (the rail's worker does, on its next tick, once the token is
there); keep a refresh token (none is asked for); log a code, a state, a binding, a token, a grant, a secret or a
response body (errors name the step and the HTTP status, nothing else); follow a redirect except the store's
apex <-> www hop (services/merchant_ucp_checkout._sibling_host, both guards re-run).

UNVERIFIED until the S2 staging run on a development store [A]: PKCE (not on Shopify's page; a developer reports it
works), the audience being the store's own domain rather than its myshopify domain, and how the token rides on the
UCP calls (the worker's PR).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, Optional, Tuple
from urllib.parse import quote, urlencode, urlsplit

import httpx

import db.shop_pay_rail_ledger as ledger
from services import merchant_ucp_checkout as ucp_transport
from services.agent_card_issuance import resolves_only_public, validate_merchant_domain
from utils.token_cipher import TokenCipher, TokenCipherConfigError, TokenCipherError

logger = logging.getLogger(__name__)

# ── configuration ────────────────────────────────────────────────────────────────────────────

LOGIN_ENABLED_ENV = "SHOP_PAY_LOGIN_ENABLED"
CLIENT_ID_ENV = "SHOP_PAY_CLIENT_ID"
#: Read only at the moment of an exchange, never kept, never logged, never returned.
CLIENT_SECRET_ENV = "SHOP_PAY_CLIENT_SECRET"
REDIRECT_URI_ENV = "SHOP_PAY_REDIRECT_URI"
#: The HMAC key of `state` and of the derived PKCE verifier. At least STATE_KEY_MIN_LENGTH characters.
STATE_KEY_ENV = "SHOP_PAY_LOGIN_STATE_KEY"
#: The key ring that seals the buyer-linked token (utils/token_cipher: `kid:base64url(32 bytes)`, comma separated).
TOKEN_KEYS_ENV = "SHOP_PAY_TOKEN_KEYS"
SCOPES_ENV = "SHOP_PAY_LOGIN_SCOPES"
STORE_ISSUER_HOSTS_ENV = "SHOP_PAY_STORE_ISSUER_HOSTS"

SHOP_ACCOUNTS_HOST = "accounts.shop.app"
SHOP_METADATA_URL = f"https://{SHOP_ACCOUNTS_HOST}/.well-known/oauth-authorization-server"
DEFAULT_SCOPES: Tuple[str, ...] = ("openid", "dev.ucp.shopping.checkout:manage")
DEFAULT_STORE_ISSUER_HOSTS: Tuple[str, ...] = ("shopify.com",)
STATE_KEY_MIN_LENGTH = 32
STATE_TTL_SECONDS = 600
#: The WHOLE network part of a start or a callback, every read and every hop together. A per-read timeout alone lets
#: a store that drips one byte at a time hold a request open indefinitely (PR 3 review).
CHAIN_DEADLINE_SECONDS = 25.0
#: "a JWT that expires after 60 minutes" and is not refreshed. The row keeps a minute less.
TOKEN_LIFETIME_SECONDS = 3600
TOKEN_EXPIRY_MARGIN_SECONDS = 60
#: The consent the buyer gives before the sign-in opens (the page's "Agree and continue with Shop Pay").
CONSENT_STEP = "wallet_sign_in"

_TRUTHY = frozenset({"1", "true", "on", "yes"})
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_SCOPE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_PURCHASE_ID_RE = re.compile(r"^sp_[0-9a-f]{24}\Z")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+\Z")
_BINDING_RE = re.compile(r"^[A-Za-z0-9_-]{43}\Z")
#: An authorization code and an OAuth error code as they come back on the redirect.
_CODE_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{1,2048}\Z")
_OAUTH_ERROR_RE = re.compile(r"^[a-z_]{1,64}\Z")
#: A token we pass on (never parsed): printable ASCII, no space, bounded.
_TOKEN_RE = re.compile(r"^[!-~]{1,8192}\Z")
#: A URL path we will put on the wire: plain segments only.
_PATH_RE = re.compile(r"^(?:/[A-Za-z0-9._~-]+)*/?\Z")
_STATE_MAX_CHARS = 1024
_RESPONSE_LIMIT_BYTES = 64 * 1024
_TIMEOUT_SECONDS = 10.0
_METADATA_TTL_SECONDS = 3600
_STATE_TAG = b"shop-pay-login-state/v1|"
_PKCE_TAG = b"shop-pay-login-pkce/v1|"
_PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"
_AS_METADATA_PATH = "/.well-known/oauth-authorization-server"
_GRANT_TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
_GRANT_JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"
_TOKEN_TYPE_ACCESS = "urn:ietf:params:oauth:token-type:access_token"
_TOKEN_TYPE_JWT = "urn:ietf:params:oauth:token-type:jwt"


def login_enabled() -> bool:
    return (os.getenv(LOGIN_ENABLED_ENV) or "").strip().lower() in _TRUTHY


@dataclass(frozen=True)
class LoginConfig:
    client_id: str
    redirect_uri: str
    state_key: bytes
    scopes: Tuple[str, ...]
    issuer_hosts: FrozenSet[str]

    def __repr__(self) -> str:  # never print the state key
        return f"LoginConfig(client_id={self.client_id!r}, redirect_uri={self.redirect_uri!r})"


def _https_url_ok(url: str) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and bool(parts.hostname) and not parts.username and not parts.password
            and port in (None, 443) and not parts.fragment and not parts.query and url.isascii()
            and url.isprintable() and len(url) <= 512 and bool(_PATH_RE.match(parts.path or "/"))
            and not any(segment in (".", "..") for segment in (parts.path or "/").split("/")))


def config() -> Optional[LoginConfig]:
    """The whole configuration, or None when ANY part is missing or malformed (the login is then unavailable, never
    half open). The client secret is checked for presence only; its value is read at the exchange."""
    client_id = (os.getenv(CLIENT_ID_ENV) or "").strip()
    redirect_uri = (os.getenv(REDIRECT_URI_ENV) or "").strip()
    state_key = (os.getenv(STATE_KEY_ENV) or "").strip()
    has_secret = bool((os.getenv(CLIENT_SECRET_ENV) or "").strip())
    raw_scopes = (os.getenv(SCOPES_ENV) or "").split()
    raw_hosts = [h.strip().lower() for h in (os.getenv(STORE_ISSUER_HOSTS_ENV) or "").split(",") if h.strip()]
    scopes = tuple(dict.fromkeys(raw_scopes)) or DEFAULT_SCOPES
    hosts = frozenset(raw_hosts or DEFAULT_STORE_ISSUER_HOSTS)
    if (not _CLIENT_ID_RE.match(client_id) or not has_secret or len(state_key) < STATE_KEY_MIN_LENGTH
            or not _https_url_ok(redirect_uri) or not all(_SCOPE_RE.match(s) for s in scopes)
            or not all(validate_merchant_domain(h) == h for h in hosts)):
        return None
    return LoginConfig(client_id, redirect_uri, state_key.encode("utf-8"), scopes, hosts)


def token_cipher() -> Optional[TokenCipher]:
    try:
        return TokenCipher.from_env(TOKEN_KEYS_ENV)
    except TokenCipherConfigError:
        return None


def ready() -> bool:
    """Whether a login could start now: its flag on, its configuration whole, its key ring valid."""
    return login_enabled() and config() is not None and token_cipher() is not None


def token_aad(purchase_id: str, agent_id: str, agent_user_ref_hash: str) -> str:
    """The sealed token is bound to its row AND its owner: a ciphertext copied to another row does not open."""
    return f"shop_pay_purchases.buyer_token_ciphertext:{purchase_id}:{agent_id}:{agent_user_ref_hash}"


def open_buyer_token(row: Dict[str, Any], *, now: Optional[datetime] = None) -> Optional[str]:
    """The buyer-linked token of a row read by `get_purchase_internal`, or None: no token, past its expiry, no key
    ring, or a ciphertext that does not open for this row. For the rail's worker and sender only."""
    sealed = row.get("buyer_token_ciphertext")
    expires_at = row.get("buyer_token_expires_at")
    if not sealed or not isinstance(expires_at, datetime):
        return None
    moment = now or datetime.now(timezone.utc)
    if (expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=timezone.utc)) <= moment:
        return None
    cipher = token_cipher()
    if cipher is None:
        return None
    try:
        return cipher.decrypt(str(sealed), aad=token_aad(
            str(row.get("id") or ""), str(row.get("agent_id") or ""), str(row.get("agent_user_ref_hash") or "")))
    except TokenCipherError:
        logger.warning("shop_pay_login: a sealed token did not open for its row")
        return None


# ── outcomes ─────────────────────────────────────────────────────────────────────────────────


class LoginRefused(Exception):
    """A named refusal. `code` is safe to show the gateway; nothing else from the exchange is carried."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


#: Codes `finish` and `begin` raise, and what the route answers for each.
REFUSAL_STATUS: Dict[str, int] = {
    "login_unavailable": 503,      # not configured, or Shop / the store did not answer: try again later
    "login_invalid": 400,          # a state or binding that is not ours, or a malformed code
    "login_expired": 409,          # the state's 10 minutes are over: start the sign-in again
    "login_declined": 409,         # Shop answered with an error instead of a code (the buyer closed or declined)
    "login_closed": 409,           # the purchase no longer waits for a sign-in, or already holds a token
    "login_failed": 409,           # Shop refused the code: start the sign-in again
    "store_not_supported": 409,    # the store names no allowed authorization server, or Shop will not grant for it
    "store_refused": 409,          # the store's authorization server refused the grant
    "purchase_not_found": 404,
}


@dataclass(frozen=True)
class LoginStart:
    authorize_url: str
    binding: str
    expires_at: datetime


@dataclass(frozen=True)
class LoginDone:
    purchase_id: str
    agent_id: str


# ── state and PKCE ───────────────────────────────────────────────────────────────────────────


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    if not _B64URL_RE.match(text):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _binding_hash(binding: str) -> str:
    return hashlib.sha256(binding.encode("ascii")).hexdigest()


def pkce_verifier(cfg: LoginConfig, nonce: str) -> str:
    """43 characters of base64url (RFC 7636 allows 43-128), derived: the same state always gives the same verifier."""
    return _b64(hmac.new(cfg.state_key, _PKCE_TAG + nonce.encode("ascii"), hashlib.sha256).digest())


def pkce_challenge(verifier: str) -> str:
    return _b64(hashlib.sha256(verifier.encode("ascii")).digest())


def _mac(cfg: LoginConfig, body: str) -> str:
    return _b64(hmac.new(cfg.state_key, _STATE_TAG + body.encode("ascii"), hashlib.sha256).digest())


def mint_state(cfg: LoginConfig, *, purchase_id: str, agent_id: str, binding: str, now: float) -> Tuple[str, str, int]:
    """(state, nonce, expires_at epoch seconds)."""
    nonce = _b64(secrets.token_bytes(16))
    expires = int(now) + STATE_TTL_SECONDS
    payload = {"v": 1, "p": purchase_id, "a": agent_id, "b": _binding_hash(binding), "n": nonce, "e": expires}
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"v1.{body}.{_mac(cfg, body)}", nonce, expires


def read_state(cfg: LoginConfig, state: Any, binding: Any, *, now: float) -> Dict[str, Any]:
    """The state's payload, or LoginRefused: `login_invalid` (not ours, tampered, or the wrong binding: one code for
    all three, so the answer tells a forger nothing) or `login_expired` (ours, and over)."""
    if not isinstance(state, str) or len(state) > _STATE_MAX_CHARS or not isinstance(binding, str) \
            or not _BINDING_RE.match(binding):
        raise LoginRefused("login_invalid")
    parts = state.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        raise LoginRefused("login_invalid")
    _, body, mac = parts
    if not _B64URL_RE.match(body) or not hmac.compare_digest(mac.encode("ascii", "replace"),
                                                             _mac(cfg, body).encode("ascii")):
        raise LoginRefused("login_invalid")
    try:
        payload = json.loads(_unb64(body))
    except (ValueError, UnicodeDecodeError):
        raise LoginRefused("login_invalid") from None
    if not isinstance(payload, dict) or payload.get("v") != 1 \
            or not _PURCHASE_ID_RE.match(str(payload.get("p") or "")) \
            or not _AGENT_ID_RE.match(str(payload.get("a") or "")) \
            or not _B64URL_RE.match(str(payload.get("n") or "")) \
            or not isinstance(payload.get("e"), int) or isinstance(payload.get("e"), bool):
        raise LoginRefused("login_invalid")
    if not hmac.compare_digest(str(payload.get("b") or "").encode("ascii", "replace"),
                               _binding_hash(binding).encode("ascii")):
        raise LoginRefused("login_invalid")
    if payload["e"] <= now:
        raise LoginRefused("login_expired")
    return payload


# ── the wire ─────────────────────────────────────────────────────────────────────────────────


def _new_client() -> httpx.AsyncClient:
    """One place every request of the chain is made from (tests swap it). No redirects, no proxy from the env."""
    return httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False, trust_env=False)


class _WireError(Exception):
    """No usable answer: the step's caller turns it into a named refusal. Carries the HTTP status, never a body."""

    def __init__(self, step: str, status: Optional[int] = None):
        super().__init__(step)
        self.step = step
        self.status = status


def _json_object(resp: Any, step: str) -> Dict[str, Any]:
    if resp.refused_encoding or resp.over_limit:
        raise _WireError(step, resp.status_code)
    try:
        doc = resp.json()
    except Exception:  # noqa: BLE001 - any parse fault (RecursionError included) is "no usable answer"
        raise _WireError(step, resp.status_code) from None
    if not isinstance(doc, dict):
        raise _WireError(step, resp.status_code)
    return doc


async def _get_json(client: Any, url: str, step: str, *, store: bool = False,
                    ) -> Tuple[int, Dict[str, str], Optional[Dict[str, Any]]]:
    """GET a JSON object: (status, headers, object or None). A store's unreadable 200 is (200, headers, None), "no
    usable answer from this store"; Shop's is a _WireError, "try again later"."""
    try:
        resp = await ucp_transport._read_bounded(
            client, "GET", url, headers={"Accept": "application/json"}, limit=_RESPONSE_LIMIT_BYTES)
    except Exception as exc:  # noqa: BLE001 - a transport fault of any class is "no answer"
        logger.warning("shop_pay_login: %s unreachable error_type=%s", step, type(exc).__name__)
        raise _WireError(step) from None
    if resp.status_code != 200:
        return resp.status_code, dict(resp.headers), None
    try:
        return 200, dict(resp.headers), _json_object(resp, step)
    except _WireError:
        if store:
            return 200, dict(resp.headers), None
        raise


async def _post_form(client: Any, url: str, form: Dict[str, str], step: str) -> Tuple[int, Optional[Dict[str, Any]]]:
    """POST a form to a token endpoint. (status, JSON object or None). A 4xx with an unreadable body is (status, None);
    a 5xx, a transport fault or an unreadable 2xx raises _WireError."""
    content = urlencode(form, quote_via=quote).encode("ascii")
    try:
        resp = await ucp_transport._read_bounded(
            client, "POST", url, content=content, limit=_RESPONSE_LIMIT_BYTES,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    except Exception as exc:  # noqa: BLE001
        logger.warning("shop_pay_login: %s unreachable error_type=%s", step, type(exc).__name__)
        raise _WireError(step) from None
    if 200 <= resp.status_code < 300:
        return resp.status_code, _json_object(resp, step)
    if 400 <= resp.status_code < 500:
        logger.info("shop_pay_login: %s refused status=%s", step, resp.status_code)
        try:
            return resp.status_code, _json_object(resp, step)
        except _WireError:
            return resp.status_code, None
    logger.warning("shop_pay_login: %s failed status=%s", step, resp.status_code)
    raise _WireError(step, resp.status_code)


def _endpoint_on(url: Any, host: str) -> Optional[str]:
    """`url` rebuilt from its parts if it is https on exactly `host` with a plain path; else None."""
    if not isinstance(url, str) or not _https_url_ok(url):
        return None
    parts = urlsplit(url)
    if (parts.hostname or "").lower() != host:
        return None
    return f"https://{host}{parts.path or '/'}"


_shop_metadata_cache: Dict[str, Any] = {}


async def shop_endpoints(client: Any) -> Tuple[str, str]:
    """(authorization_endpoint, token_endpoint) from Shop's own metadata, both on accounts.shop.app. Cached an hour."""
    cached = _shop_metadata_cache.get("value")
    if cached and cached[0] > time.monotonic():
        return cached[1]
    status, _headers, doc = await _get_json(client, SHOP_METADATA_URL, "shop_metadata")
    if doc is None:
        logger.warning("shop_pay_login: shop_metadata status=%s", status)
        raise _WireError("shop_metadata", status)
    authorize = _endpoint_on(doc.get("authorization_endpoint"), SHOP_ACCOUNTS_HOST)
    token = _endpoint_on(doc.get("token_endpoint"), SHOP_ACCOUNTS_HOST)
    if doc.get("issuer") not in (f"https://{SHOP_ACCOUNTS_HOST}", f"https://{SHOP_ACCOUNTS_HOST}/") \
            or authorize is None or token is None:
        logger.warning("shop_pay_login: shop_metadata names endpoints we do not use")
        raise _WireError("shop_metadata", status)
    _shop_metadata_cache["value"] = (time.monotonic() + _METADATA_TTL_SECONDS, (authorize, token))
    return authorize, token


def _issuer_parts(issuer: Any, allowed_hosts: FrozenSet[str]) -> Optional[Tuple[str, str]]:
    """(host, path) of an issuer on an allowed host, or None."""
    if not isinstance(issuer, str) or not _https_url_ok(issuer):
        return None
    parts = urlsplit(issuer)
    host = (parts.hostname or "").lower()
    path = (parts.path or "").rstrip("/")
    if host not in allowed_hosts or ".." in path:
        return None
    return host, path


async def _public(host: str) -> bool:
    """services/agent_card_issuance.resolves_only_public, off the event loop: its getaddrinfo blocks."""
    return bool(await asyncio.to_thread(resolves_only_public, host))


async def store_token_endpoint(client: Any, domain: str, cfg: LoginConfig) -> str:
    """The token endpoint of the store's authorization server (RFC 9728 then RFC 8414). LoginRefused
    `store_not_supported` when the store names none we accept; _WireError when it does not answer."""
    if validate_merchant_domain(domain) != domain:
        raise LoginRefused("store_not_supported")
    try:
        public = await _public(domain)
    except (ValueError, UnicodeError):
        public = False
    if not public:
        raise LoginRefused("store_not_supported")
    status, headers, doc = await _get_json(client, f"https://{domain}{_PROTECTED_RESOURCE_PATH}", "store_resource", store=True)
    if status in ucp_transport._HOP_STATUSES:
        sibling = ucp_transport._sibling_host(domain, headers.get("location", ""), _PROTECTED_RESOURCE_PATH)
        try:
            sibling_ok = bool(sibling) and validate_merchant_domain(sibling) == sibling \
                and await _public(sibling)
        except (ValueError, UnicodeError):
            sibling_ok = False
        if sibling_ok:
            status, headers, doc = await _get_json(
                client, f"https://{sibling}{_PROTECTED_RESOURCE_PATH}", "store_resource", store=True)
    if status >= 500:
        raise _WireError("store_resource", status)
    servers = (doc or {}).get("authorization_servers")
    issuer = servers[0] if isinstance(servers, list) and servers else None
    parts = _issuer_parts(issuer, cfg.issuer_hosts)
    if parts is None:
        logger.info("shop_pay_login: store names no usable authorization server status=%s", status)
        raise LoginRefused("store_not_supported")
    host, path = parts
    status, _headers, meta = await _get_json(client, f"https://{host}{_AS_METADATA_PATH}{path}", "store_issuer",
                                         store=True)
    if status >= 500:
        raise _WireError("store_issuer", status)
    if meta is None or str(meta.get("issuer") or "").rstrip("/") != f"https://{host}{path}":
        logger.info("shop_pay_login: store issuer metadata unusable status=%s", status)
        raise LoginRefused("store_not_supported")
    endpoint = _endpoint_on(meta.get("token_endpoint"), host)
    if endpoint is None:
        raise LoginRefused("store_not_supported")
    return endpoint


def _token_from(doc: Optional[Dict[str, Any]]) -> Optional[str]:
    token = (doc or {}).get("access_token")
    return token if isinstance(token, str) and _TOKEN_RE.match(token) else None


def _whole_seconds(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def token_lifetime(doc: Optional[Dict[str, Any]], token: str, *, now: float) -> Optional[int]:
    """Seconds the buyer-linked token may be kept, at most TOKEN_LIFETIME_SECONDS, or None (refuse it).

    `expires_in`, when the answer has one, must be a positive whole number. Shopify's page shows the redemption answer
    WITHOUT one ("a JWT that expires after 60 minutes"), so with none the JWT's own `exp` claim is read: unverified,
    and used only to SHORTEN what we keep, never to trust the token. Neither readable: None."""
    doc = doc or {}
    if "expires_in" in doc:
        seconds = _whole_seconds(doc["expires_in"])
        return min(seconds, TOKEN_LIFETIME_SECONDS) if seconds is not None and seconds > 0 else None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        claims = json.loads(_unb64(parts[1]))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    exp = _whole_seconds(claims.get("exp")) if isinstance(claims, dict) else None
    if exp is None or exp <= now:
        return None
    return min(int(exp - now), TOKEN_LIFETIME_SECONDS)


# ── begin and finish ─────────────────────────────────────────────────────────────────────────


async def begin(purchase_id: str, agent_id: str, agent_user_ref_hash: str) -> LoginStart:
    """Start the sign-in for a purchase waiting for it. The caller has checked the dial, the key, the owner and the
    consent; this checks the row again and mints the state. Nothing is written."""
    cfg = config()
    if cfg is None or token_cipher() is None:
        raise LoginRefused("login_unavailable")
    if not _PURCHASE_ID_RE.match(str(purchase_id or "")) or not _AGENT_ID_RE.match(str(agent_id or "")):
        raise LoginRefused("purchase_not_found")
    row = await ledger.get_purchase_for_owner(purchase_id, agent_id, agent_user_ref_hash)
    if row is None:
        raise LoginRefused("purchase_not_found")
    if row.get("state") != "awaiting_shop_login" or row.get("buyer_token_expires_at") is not None:
        raise LoginRefused("login_closed")
    try:
        async with asyncio.timeout(CHAIN_DEADLINE_SECONDS), _new_client() as client:
            authorize_endpoint, _token_endpoint = await shop_endpoints(client)
    except (_WireError, TimeoutError) as exc:
        if isinstance(exc, TimeoutError):
            logger.warning("shop_pay_login: start passed its deadline")
        raise LoginRefused("login_unavailable") from None
    binding = _b64(secrets.token_bytes(32))
    state, nonce, expires = mint_state(cfg, purchase_id=purchase_id, agent_id=agent_id, binding=binding,
                                       now=time.time())
    query = urlencode({
        "response_type": "code",
        "client_id": cfg.client_id,
        "redirect_uri": cfg.redirect_uri,
        "scope": " ".join(cfg.scopes),
        "state": state,
        "code_challenge": pkce_challenge(pkce_verifier(cfg, nonce)),
        "code_challenge_method": "S256",
    }, quote_via=quote)
    return LoginStart(f"{authorize_endpoint}?{query}", binding,
                      datetime.fromtimestamp(expires, tz=timezone.utc))


async def finish(*, state: Any, binding: Any, code: Any = None, error: Any = None,
                 owner_for: Any) -> LoginDone:
    """Run the chain for the code Shop sent back and seal the token on the row. `owner_for(purchase_id, agent_id)`
    is the caller's scoped read of the purchase's owner hash (None: not found). LoginRefused on every path that
    writes nothing."""
    cfg = config()
    cipher = token_cipher()
    if cfg is None or cipher is None:
        raise LoginRefused("login_unavailable")
    payload = read_state(cfg, state, binding, now=time.time())
    if error is not None:
        if code is not None or not isinstance(error, str) or not _OAUTH_ERROR_RE.match(error):
            raise LoginRefused("login_invalid")
        logger.info("shop_pay_login: Shop answered error=%s", error)
        raise LoginRefused("login_declined")
    if not isinstance(code, str) or not _CODE_RE.match(code):
        raise LoginRefused("login_invalid")
    purchase_id, agent_id = payload["p"], payload["a"]
    owner = await owner_for(purchase_id, agent_id)
    if not owner:
        raise LoginRefused("purchase_not_found")
    row = await ledger.get_purchase_for_owner(purchase_id, agent_id, owner)
    if row is None:
        raise LoginRefused("purchase_not_found")
    if row.get("state") != "awaiting_shop_login" or row.get("buyer_token_expires_at") is not None:
        raise LoginRefused("login_closed")
    try:
        async with asyncio.timeout(CHAIN_DEADLINE_SECONDS), _new_client() as client:
            store_endpoint = await store_token_endpoint(client, str(row.get("merchant_domain") or ""), cfg)
            _authorize, shop_token_endpoint = await shop_endpoints(client)
            secret = (os.getenv(CLIENT_SECRET_ENV) or "").strip()
            if not secret:
                raise LoginRefused("login_unavailable")
            client_auth = {"client_id": cfg.client_id, "client_secret": secret}
            status, doc = await _post_form(client, shop_token_endpoint, {
                "grant_type": "authorization_code", "code": code, "redirect_uri": cfg.redirect_uri,
                "code_verifier": pkce_verifier(cfg, payload["n"]), **client_auth}, "shop_code")
            shop_token = _token_from(doc) if status < 300 else None
            if shop_token is None:
                raise LoginRefused("login_failed")
            status, doc = await _post_form(client, shop_token_endpoint, {
                "grant_type": _GRANT_TOKEN_EXCHANGE, "subject_token": shop_token,
                "subject_token_type": _TOKEN_TYPE_ACCESS, "requested_token_type": _TOKEN_TYPE_JWT,
                "audience": str(row["merchant_domain"]), **client_auth}, "shop_grant")
            del shop_token
            grant = _token_from(doc) if status < 300 else None
            if grant is None or (doc or {}).get("issued_token_type", _TOKEN_TYPE_JWT) != _TOKEN_TYPE_JWT:
                raise LoginRefused("store_not_supported")
            status, doc = await _post_form(client, store_endpoint, {
                "grant_type": _GRANT_JWT_BEARER, "assertion": grant, "scope": " ".join(cfg.scopes),
                **client_auth}, "store_token")
            del grant, client_auth, secret
            token = _token_from(doc) if status < 300 else None
            if token is None:
                raise LoginRefused("store_refused")
            lifetime = token_lifetime(doc, token, now=time.time())
            if lifetime is None or lifetime <= TOKEN_EXPIRY_MARGIN_SECONDS:
                raise LoginRefused("store_refused")
    except (_WireError, TimeoutError) as exc:
        if isinstance(exc, TimeoutError):
            logger.warning("shop_pay_login: callback passed its deadline")
        raise LoginRefused("login_unavailable") from None
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=lifetime - TOKEN_EXPIRY_MARGIN_SECONDS)
    sealed = cipher.encrypt(token, aad=token_aad(purchase_id, agent_id, owner))
    del token
    if not await ledger.record_buyer_token(purchase_id, agent_id, owner, ciphertext=sealed, expires_at=expires_at):
        raise LoginRefused("login_closed")
    logger.info("shop_pay_login: buyer-linked token sealed purchase_id=%s", purchase_id)
    return LoginDone(purchase_id, agent_id)
