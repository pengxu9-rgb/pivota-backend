"""
MCP OAuth Authorization Server — HTTP router.

Self-hosted AS so native frontier MCP clients connect to the Pivota Agent `/mcp` keyless:
discovery + DCR + /authorize (reusing the existing buyer accounts login + consent) + /token.
Flag-gated by MCP_OAUTH_AS_ENABLED; the security logic lives in services/mcp_oauth_flow.py
(unit-tested) and services/mcp_oauth_as.py (crypto core).

Persistence is a thin store over the shared `database`; set MCP_OAUTH_AS_STORE=memory for tests.
"""

from __future__ import annotations

import hmac
import html
import json
import os
import re
import secrets
import time
from hashlib import sha256
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, HTMLResponse

from config.platform import is_deployed
from db import mcp_oauth_admission as admission, mcp_open_discovery as registry
from services import mcp_oauth_as as core, mcp_open_discovery as discovery
from services import agent_rollout, mcp_oauth_flow as flow, url_pilot_registry as isolated
from services.mcp_oauth_flow import InMemoryStore, OAuthFlowError
from services.mcp_purchase_clients import purchase_agent_id, purchase_callback_allowed as _purchase_callback_allowed

router = APIRouter(tags=["mcp-oauth-as"])


def _enabled() -> bool:
    return (os.getenv("MCP_OAUTH_AS_ENABLED") or "").strip() == "1"


def _not_found() -> JSONResponse:
    return JSONResponse({"error": "not_found"}, status_code=404)


def _err(e: OAuthFlowError) -> JSONResponse:
    return JSONResponse({"error": e.error, "error_description": e.description}, status_code=e.status)


# --------------------------------------------------------------------------- store

_MEMORY_STORE = InMemoryStore()


class PostgresStore:
    """OAuthStore backed by the shared `database` (raw SQL; hashes only for codes/refresh)."""

    _ensured = False
    discovery_grant = staticmethod(registry.discovery_grant)
    discovery_account = staticmethod(registry.discovery_account)
    discovery_apps = staticmethod(registry.discovery_apps)
    revoke_discovery = staticmethod(registry.revoke_discovery)

    async def _ensure(self) -> None:
        if PostgresStore._ensured:
            return
        from db.database import database
        await database.execute("""
            CREATE TABLE IF NOT EXISTS mcp_oauth_clients (
                client_id TEXT PRIMARY KEY,
                client_secret_hash TEXT,
                redirect_uris JSONB NOT NULL,
                token_endpoint_auth_method TEXT NOT NULL,
                client_name TEXT,
                created_at BIGINT NOT NULL
            )""")
        await database.execute("""
            CREATE TABLE IF NOT EXISTS mcp_oauth_codes (
                code_hash TEXT PRIMARY KEY,
                client_id TEXT NOT NULL,
                redirect_uri TEXT NOT NULL,
                code_challenge TEXT NOT NULL,
                scope TEXT NOT NULL,
                resource TEXT NOT NULL,
                subject TEXT NOT NULL,
                expires_at BIGINT NOT NULL,
                consumed_at BIGINT,
                created_at BIGINT NOT NULL
            )""")
        await database.execute("""
            CREATE TABLE IF NOT EXISTS mcp_oauth_refresh (
                token_hash TEXT PRIMARY KEY,
                client_id TEXT NOT NULL,
                subject TEXT NOT NULL,
                resource TEXT NOT NULL,
                scope TEXT NOT NULL,
                expires_at BIGINT NOT NULL,
                revoked_at BIGINT,
                created_at BIGINT NOT NULL
            )""")
        await database.execute("""
            CREATE TABLE IF NOT EXISTS mcp_oauth_consents (
                subject TEXT NOT NULL,
                client_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                created_at BIGINT NOT NULL
            )""")
        PostgresStore._ensured = True

    async def save_client(self, record):
        from db.database import database
        await self._ensure()
        await database.execute(
            """INSERT INTO mcp_oauth_clients
               (client_id, client_secret_hash, redirect_uris, token_endpoint_auth_method, client_name, created_at)
               VALUES (:client_id, :secret, :redirect_uris, :method, :name, :created_at)""",
            {"client_id": record["client_id"], "secret": record["client_secret_hash"],
             "redirect_uris": json.dumps(record["redirect_uris"]),
             "method": record["token_endpoint_auth_method"], "name": record["client_name"],
             "created_at": record["created_at"]},
        )

    async def save_discovery_client(self, record, origin):
        await self._ensure()
        await registry.register(record, origin)

    async def get_client(self, client_id):
        if discovery.discovery_client(client_id):
            if not discovery.resource():
                return None
            return await registry.get_client(client_id)
        from db.database import database
        await self._ensure()
        row = await database.fetch_one(
            "SELECT * FROM mcp_oauth_clients WHERE client_id = :id", {"id": client_id})
        if not row:
            return None
        d = dict(row)
        ru = d.get("redirect_uris")
        d["redirect_uris"] = ru if isinstance(ru, list) else json.loads(ru)
        return d

    async def save_code(self, code_hash, data):
        from db.database import database
        await self._ensure()
        await database.execute(
            """INSERT INTO mcp_oauth_codes
               (code_hash, client_id, redirect_uri, code_challenge, scope, resource, subject, expires_at, created_at)
               VALUES (:h, :client_id, :redirect_uri, :cc, :scope, :resource, :subject, :exp, :created_at)""",
            {"h": code_hash, "client_id": data["client_id"], "redirect_uri": data["redirect_uri"],
             "cc": data["code_challenge"], "scope": data["scope"], "resource": data["resource"],
             "subject": data["subject"], "exp": data["expires_at"], "created_at": data["created_at"]},
        )

    async def get_code(self, code_hash):
        from db.database import database
        await self._ensure()
        row = await database.fetch_one(
            "SELECT * FROM mcp_oauth_codes WHERE code_hash = :h AND consumed_at IS NULL", {"h": code_hash})
        return dict(row) if row else None

    async def consume_code(self, code_hash):
        from db.database import database
        await self._ensure()
        # atomic single-use: only the first UPDATE that flips consumed_at wins
        row = await database.fetch_one(
            """UPDATE mcp_oauth_codes SET consumed_at = :now
               WHERE code_hash = :h AND consumed_at IS NULL RETURNING code_hash""",
            {"h": code_hash, "now": int(time.time())})
        return bool(row)

    async def save_refresh(self, token_hash, data):
        from db.database import database
        await self._ensure()
        await database.execute(
            """INSERT INTO mcp_oauth_refresh
               (token_hash, client_id, subject, resource, scope, expires_at, created_at)
               VALUES (:h, :client_id, :subject, :resource, :scope, :exp, :created_at)""",
            {"h": token_hash, "client_id": data["client_id"], "subject": data["subject"],
             "resource": data["resource"], "scope": data["scope"], "exp": data["expires_at"],
             "created_at": data["created_at"]},
        )

    async def get_refresh(self, token_hash):
        from db.database import database
        await self._ensure()
        row = await database.fetch_one(
            "SELECT * FROM mcp_oauth_refresh WHERE token_hash = :h AND revoked_at IS NULL", {"h": token_hash})
        return dict(row) if row else None

    async def revoke_refresh(self, token_hash):
        from db.database import database
        await self._ensure()
        row = await database.fetch_one(
            """UPDATE mcp_oauth_refresh SET revoked_at = :now
               WHERE token_hash = :h AND revoked_at IS NULL RETURNING token_hash""",
            {"h": token_hash, "now": int(time.time())})
        return bool(row)


def get_store():
    if (os.getenv("MCP_OAUTH_AS_STORE") or "").strip() == "memory":
        return _MEMORY_STORE
    return PostgresStore()


# ---------------------------------------------------------------- consent-request signing

def _request_secret() -> bytes:
    secret = (os.getenv("MCP_OAUTH_AS_REQUEST_SECRET") or os.getenv("CONFIRMATION_SECRET") or "").strip()
    if not secret:
        raise OAuthFlowError("server_error", "MCP_OAUTH_AS_REQUEST_SECRET not configured", status=500)
    return secret.encode("utf-8")


CONSENT_REQUEST_TTL_SECONDS = 600
CONSENT_COOKIE = "__Host-mcp_consent"


def _admission_enabled():
    return os.getenv("MCP_OAUTH_AS_ADMISSION_ENABLED") == "1"


def _consent_mac(blob: str) -> str:
    # Old and new workers must reject each other's forms during a rollout or rollback.
    prefix = b"mcp-consent-v2:" if _admission_enabled() else b""
    return hmac.new(_request_secret(), prefix + blob.encode("utf-8"), sha256).hexdigest()


def _sign_request(validated: Dict[str, Any]) -> str:
    payload = {**validated, "_iat": int(time.time())}
    if _admission_enabled():
        payload["_nonce"] = secrets.token_hex(32)
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    mac = _consent_mac(blob)
    import base64
    return base64.urlsafe_b64encode(blob.encode("utf-8")).decode() + "." + mac


def _verify_request(signed: str) -> Dict[str, Any]:
    import base64
    try:
        b64, mac = signed.split(".", 1)
        blob = base64.urlsafe_b64decode(b64.encode()).decode("utf-8")
    except Exception:
        raise OAuthFlowError("invalid_request", "tampered consent request")
    if not mac.isascii() or not hmac.compare_digest(_consent_mac(blob), mac):
        raise OAuthFlowError("invalid_request", "bad consent request signature")
    payload = json.loads(blob)
    iat = payload.pop("_iat", None)
    payload.pop("_nonce", None)
    if not isinstance(iat, int) or int(time.time()) - iat > CONSENT_REQUEST_TTL_SECONDS:
        raise OAuthFlowError("invalid_request", "consent request expired")
    return payload


# ---------------------------------------------------------------- guest subject cookie

GUEST_COOKIE_NAME = "mcp_guest_subject"
# 400 days — the practical browser ceiling; refreshed on each authorize so an active guest keeps
# one stable user_ref (and thus one order history) across sessions.
GUEST_COOKIE_MAX_AGE = 400 * 24 * 60 * 60


def _sign_guest_cookie(subject: str) -> str:
    mac = hmac.new(_request_secret(), subject.encode("utf-8"), sha256).hexdigest()
    return f"{subject}.{mac}"


def _read_guest_cookie(request: Request) -> Optional[str]:
    """Return the signed cookie's subject iff the signature verifies AND it is a guest subject.

    Signing prevents an attacker from pinning a victim's browser to an arbitrary/crafted subject
    (fixation): a tampered value fails the MAC and is ignored, so a fresh subject is minted.
    The namespace re-check is belt-and-suspenders against any value that somehow verified.
    """
    raw = request.cookies.get(GUEST_COOKIE_NAME)
    if not raw or "." not in raw:
        return None
    subject, _, mac = raw.rpartition(".")
    if not subject or not mac:
        return None
    try:
        expected = hmac.new(_request_secret(), subject.encode("utf-8"), sha256).hexdigest()
    except OAuthFlowError:
        return None
    if not mac.isascii() or not hmac.compare_digest(expected, mac):
        return None
    if not core.is_guest_subject(subject):
        return None
    return subject


def _set_guest_cookie(response: RedirectResponse, subject: str) -> None:
    response.set_cookie(
        GUEST_COOKIE_NAME,
        _sign_guest_cookie(subject),
        max_age=GUEST_COOKIE_MAX_AGE,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )


# ---------------------------------------------------------------- buyer login seam

def _consent_cookie(request):
    value = request.cookies.get(CONSENT_COOKIE, "")
    return value if re.fullmatch("[a-f0-9]{64}", value) else None


def _consent_digest(signed, browser, request, subject):
    # The cookie is independent of login and never enters the HTML. The pending
    # record is accessible only to the original browser AND the original identity,
    # including the distinction between a fresh guest and a returning guest.
    identity = ["account", subject] if subject else ["guest", _read_guest_cookie(request)]
    data = json.dumps(["consent", signed, browser, identity]).encode()
    return hmac.new(_request_secret(), data, sha256).hexdigest()


async def resolve_buyer_subject(request: Request) -> Optional[str]:
    """Return the logged-in buyer's stable subject, or None if not authenticated.

    Reuses the existing accounts cookie session (routes.accounts_orders_api.get_accounts_principal).
    """
    try:
        from routes.accounts_orders_api import get_accounts_principal
        principal = await get_accounts_principal(request)
        return getattr(principal, "user_id", None)
    except Exception:
        return None


def _login_next_url(request: Request) -> str:
    """The URL the login UI sends the buyer back to, on the CONFIGURED public host.

    `str(request.url)` would put the request's Host header here, and the login UI round-trips
    `next` verbatim (docs/agent-checkout/MCP_OAUTH_AS_SELF_HOSTED.md): with the production edge
    forwarding any Host, that is an open redirect through the login page. Same defect class as
    the app-wide trailing-slash redirect fixed alongside it (#2349). Path and query are the
    request's own; the origin is never the client's.
    """
    from config.settings import resolve_public_api_base_url

    base = resolve_public_api_base_url().rstrip("/")
    query = request.url.query
    return f"{base}{request.url.path}" + (f"?{query}" if query else "")


def _login_redirect(request: Request) -> RedirectResponse:
    login_url = (os.getenv("MCP_OAUTH_AS_LOGIN_URL") or "").strip()
    nxt = _login_next_url(request)
    if not login_url:
        # no UI configured: tell the client to authenticate (cannot render a login here)
        return JSONResponse({"error": "login_required",
                             "error_description": "buyer must authenticate via Pivota accounts"}, status_code=401)
    sep = "&" if "?" in login_url else "?"
    return RedirectResponse(f"{login_url}{sep}{urlencode({'next': nxt})}", status_code=302)


async def _record_agent_consent(subject: str, client_id: str, scope: str) -> None:
    """Best-effort audit of the grant into the existing consent system (never blocks the flow)."""
    try:
        from db.database import database
        store = get_store()
        if isinstance(store, PostgresStore):
            await store._ensure()
        await database.execute(
            """INSERT INTO mcp_oauth_consents (subject, client_id, scope, created_at)
               VALUES (:s, :c, :sc, :t)""",
            {"s": subject, "c": client_id, "sc": scope, "t": int(time.time())},
        )
    except Exception:
        pass


# --------------------------------------------------------------------------- endpoints

@router.get("/.well-known/oauth-authorization-server")
async def as_metadata():
    if not _enabled():
        return _not_found()
    try:
        return JSONResponse(core.authorization_server_metadata())
    except core.McpOAuthAsError as e:
        return JSONResponse({"error": "server_error", "error_description": str(e)}, status_code=500)


@router.get("/.well-known/jwks.json")
async def jwks():
    if not _enabled():
        return _not_found()
    try:
        return JSONResponse(core.build_jwks())
    except core.McpOAuthAsError as e:
        return JSONResponse({"error": "server_error", "error_description": str(e)}, status_code=500)


_NO_CACHE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _admission_error(status=503, retry_after=30):
    error = "rate_limited" if status == 429 else "temporarily_unavailable"
    return JSONResponse({"error": error}, status_code=status,
                        headers={**_NO_CACHE, "Retry-After": str(retry_after)})


async def _admit(request: Request, operation: str):
    if not _admission_enabled():
        return None
    try:
        if is_deployed():
            from db.database import IS_POSTGRES
            if (not IS_POSTGRES or isinstance(get_store(), InMemoryStore)
                    or not os.getenv("MCP_OAUTH_AS_REQUEST_SECRET", "").strip()):
                return _admission_error()
        address = discovery.registration_origin(request, edge_setting="MCP_OAUTH_AS_LB_IPS")
        if not address:
            return _admission_error()
        origin = discovery.origin_key(_request_secret(), address, purpose=b"oauth-admission:")
        await admission.reserve(core.admission_budgets(operation, origin, request.query_params.get("client_id", "")))
    except admission.Limited as exc:
        return _admission_error(429, exc.retry_after)
    except Exception:
        return _admission_error()
    return None


@router.get("/.well-known/oauth-authorization-server/oauth/discovery")
async def discovery_metadata():
    if not discovery.resource():
        return _not_found()
    if not await _registry_ready():
        return _unavailable()
    return JSONResponse(discovery.metadata(), headers=_NO_CACHE)


def _unique_fields(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate registration field")
    return result


async def _registration_body(request):
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > 16384:
            raise ValueError("registration request too large")
        buf.extend(chunk)
    body = json.loads(buf, object_pairs_hook=_unique_fields)
    if not isinstance(body, dict):
        raise ValueError("object required")
    return body


@router.post("/oauth/discovery/register")
async def register_discovery(request: Request):
    if not discovery.resource():
        return _not_found()
    return await _register(request, dedicated=True)


@router.post("/oauth/register")
async def register(request: Request):
    if not _enabled():
        return _not_found()
    if refused := await _admit(request, "register"):
        return refused
    return await _register(request, dedicated=False)


async def _register(request: Request, *, dedicated: bool):
    try:
        body = await _registration_body(request)
    except (ValueError, RecursionError):
        if dedicated:
            discovery.observe("register", "invalid_request")
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)

    # The commerce issuer already uses pivota.discovery for pilot identities.
    # Only the dedicated endpoint can issue a self-service client.
    if not dedicated:
        try:
            out = await flow.register_client(get_store(), body)
            return JSONResponse(out, status_code=201, headers=_NO_CACHE)
        except core.McpOAuthAsError as e:
            return JSONResponse({"error": "invalid_client_metadata", "error_description": str(e)}, status_code=400)

    if not discovery.resource():
        return _not_found()
    admitted = False
    try:
        discovery.validate_registration(body)
        address = discovery.registration_origin(request)
        if not address:
            return _unavailable()
        origin = discovery.origin_key(_request_secret(), address)
        admitted = discovery.admission.enter(origin)
        if not admitted:
            discovery.observe("register", "limited_local")
            return JSONResponse({"error": "rate_limited"}, status_code=429, headers={**_NO_CACHE, "Retry-After": "60"})
        if not await _registry_ready():
            return _unavailable()
        out = await flow.register_client(get_store(), body, discovery_origin=origin)
    except core.McpOAuthAsError:
        discovery.observe("register", "invalid_request")
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400, headers=_NO_CACHE)
    except registry.RegistrationLimited as e:
        discovery.observe("register", f"limited_{e.args[0]}")
        retry = str(discovery.LIMITS[e.args[0]][0])
        return JSONResponse({"error": "rate_limited"}, status_code=429, headers={**_NO_CACHE, "Retry-After": retry})
    except Exception:
        # No raw SQL, contact data, redirect, token or exception details in logs.
        discovery.observe("register", "unavailable")
        return JSONResponse({"error": "temporarily_unavailable"}, status_code=503, headers=_NO_CACHE)
    finally:
        if admitted:
            discovery.admission.leave()
    discovery.observe("register", "created")
    return JSONResponse(out, status_code=201, headers=_NO_CACHE)


def _purchase_login_required(client_id: str) -> bool:
    # Even a partially provisioned legacy client must never fall through to guest login.
    return isolated.gemini_client(client_id) or (os.getenv("MCP_PURCHASE_OAUTH_ENABLED") == "1" and bool(client_id)
            and (client_id == os.getenv("MCP_PURCHASE_CLIENT_ID") or purchase_agent_id(client_id) is not None))


def _discovery_target_matches(validated: Dict[str, Any]) -> bool:
    if isolated.gemini_client(validated["client_id"]):
        return validated["resource"] == isolated.GEMINI_RESOURCE and validated["scope"] == discovery.SCOPE
    native = os.getenv("MCP_PURCHASE_RESOURCE")
    return not native or discovery.SCOPE not in validated["scope"].split() or validated["resource"] == native


def _purchase_account_binding(validated: Dict[str, Any], subject: str) -> str:
    """Bind this consent render to the account without putting its ID in the page."""
    context = ["purchase-account", validated["client_id"], validated["code_challenge"], subject]
    return hmac.new(_request_secret(), json.dumps(context).encode(), sha256).hexdigest()


def _authorize_return(nxt: str) -> Optional[str]:
    """The login page's `next`, only when it is this AS's own authorize URL on the configured public origin."""
    from config.settings import resolve_public_api_base_url

    base = urlsplit(resolve_public_api_base_url().rstrip("/"))
    try:
        got = urlsplit(nxt)
    except ValueError:
        return None
    if (got.scheme != base.scheme or got.netloc != base.netloc or got.path != "/oauth/authorize"
            or got.fragment or not got.query or len(nxt) > 4096 or any(c in nxt for c in "\\\r\n\t\"'<> ")):
        return None
    return nxt


_LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="referrer" content="no-referrer">
<title>Sign in to Pivota</title><style nonce="{nonce}">
body{{font-family:-apple-system,system-ui,sans-serif;max-width:24rem;margin:3rem auto;padding:0 1rem;color:#111}}
input,button{{font:inherit;width:100%;box-sizing:border-box;padding:.7rem;margin:.4rem 0}}
button{{background:#111;color:#fff;border:0;border-radius:6px}}#err{{color:#b00020;min-height:1.2em}}[hidden]{{display:none}}
</style></head><body><h2>Sign in to Pivota</h2>
<p>Sign in with your email to connect your Pivota account.</p>
<form id="a"><input id="email" type="email" autocomplete="email" required placeholder="you@example.com">
<button type="submit">Email me a code</button></form>
<form id="b" hidden><input id="otp" inputmode="numeric" autocomplete="one-time-code" required minlength="4" maxlength="12"
placeholder="Code from the email"><button type="submit">Sign in</button></form>
<p id="err" role="alert"></p>
<script nonce="{nonce}" id="next" type="application/json">{next_json}</script>
<script nonce="{nonce}">
(function(){{
var next=JSON.parse(document.getElementById('next').textContent),err=document.getElementById('err'),email='';
function post(path,body){{return fetch(path,{{method:'POST',credentials:'same-origin',
headers:{{'Content-Type':'application/json'}},body:JSON.stringify(body)}});}}
document.getElementById('a').addEventListener('submit',function(e){{e.preventDefault();err.textContent='';
email=document.getElementById('email').value.trim();
post('/accounts/auth/login',{{channel:'email',email:email}}).then(function(r){{
if(!r.ok){{err.textContent='Could not send a code. Check the email and try again.';return;}}
document.getElementById('a').hidden=true;document.getElementById('b').hidden=false;}},
function(){{err.textContent='Network error. Try again.';}});}});
document.getElementById('b').addEventListener('submit',function(e){{e.preventDefault();err.textContent='';
post('/accounts/auth/verify',{{channel:'email',email:email,otp:document.getElementById('otp').value.trim()}}).then(function(r){{
if(!r.ok){{err.textContent='That code did not work. Try again.';return;}}window.location.replace(next);}},
function(){{err.textContent='Network error. Try again.';}});}});
}})();
</script></body></html>"""


@router.get("/oauth/login")
async def login_page(request: Request):
    """Account sign-in for an authorize that needs a signed-in buyer (MCP_OAUTH_AS_LOGIN_URL). Served by this AS
    itself, so the accounts cookie the verify call sets is host-only on THIS host, where /oauth/authorize reads it.
    `next` must be this AS's own authorize URL; anything else is refused, never followed."""
    if not _enabled():
        return _not_found()
    nxt = _authorize_return(request.query_params.get("next") or "")
    if nxt is None:
        return JSONResponse({"error": "invalid_request", "error_description": "bad next"}, status_code=400)
    nonce = secrets.token_urlsafe(16)
    next_json = json.dumps(nxt).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    resp = HTMLResponse(_LOGIN_PAGE.format(nonce=nonce, next_json=next_json))
    resp.headers["Content-Security-Policy"] = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
        "form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@router.get("/oauth/authorize")
async def authorize(request: Request):
    if not _enabled():
        return _not_found()
    if refused := await _admit(request, "authorize"):
        return refused
    if len(request.query_params.getlist("client_id")) != 1 or (
        (discovery.discovery_client(request.query_params.get("client_id"))
         or flow.url_client(request.query_params.get("client_id")))
        and any(len(request.query_params.getlist(k)) > 1 for k in request.query_params)
    ):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    params = dict(request.query_params)
    if discovery.discovery_client(params.get("client_id")) and discovery.resource() and not await _registry_ready():
        return _unavailable()
    try:
        validated = await flow.validate_authorization_request(get_store(), params)
    except OAuthFlowError as e:
        return _err(e)
    except Exception:
        if discovery.discovery_client(params.get("client_id")) and discovery.resource():
            return _unavailable()
        raise

    open_client = discovery.discovery_client(validated["client_id"])
    if open_client and not discovery.valid_grant(validated["client_id"], validated["resource"], validated["scope"]):
        return JSONResponse({"error": "invalid_target"}, status_code=400)
    purchase = _purchase_login_required(validated["client_id"])
    if purchase and not _discovery_target_matches(validated):
        return JSONResponse({"error": "invalid_target"}, status_code=400)
    scopes = validated["scope"].split()
    if "pivota.discovery" in scopes and (not (purchase or open_client) or scopes != ["pivota.discovery"]):
        return JSONResponse({"error": "invalid_scope"}, status_code=400)
    if purchase and not _purchase_callback_allowed(validated["redirect_uri"]):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    subject = await resolve_buyer_subject(request)
    if not subject and (open_client or purchase or not core.guest_subjects_enabled()):
        return _login_redirect(request)
    review = isolated.gemini_binding(validated["client_id"])
    if isolated.gemini_client(validated["client_id"]) and (
            not review or not agent_rollout.gemini_reviewer(
                review.agent, core.issuer(), review.client, subject)):
        return JSONResponse({"error": "access_denied"}, status_code=403, headers=_NO_CACHE)

    # Either a logged-in buyer, or (guest mode) an anonymous visitor who will be assigned a
    # pseudonymous subject at approve-time. Consent is still required — it is the one
    # human-present checkpoint, and the signed request pins client/redirect/scope/resource
    # between GET and POST. The subject is NOT carried in the signed blob; it is resolved
    # again at the decision step (account session or guest cookie), so consent cannot smuggle
    # a subject.
    if open_client and not discovery.valid_grant(validated["client_id"], validated["resource"], validated["scope"], subject):
        return JSONResponse({"error": "access_denied"}, status_code=403)
    if purchase or open_client:
        validated["_purchase_account"] = _purchase_account_binding(validated, subject)
    signed = _sign_request(validated)
    try:
        client = await get_store().get_client(validated["client_id"])
    except Exception:
        if open_client:
            return _unavailable()
        raise
    client_name = html.escape((client or {}).get("client_name") or validated["client_id"])
    # Show the buyer the scope they will ACTUALLY be granted, not the raw request — a guest who
    # asked for pivota.account sees only pivota.checkout.
    # The namespace is enough to preview guest scopes. Allocate an identity only after approval.
    effective_scope = core.clamp_scope_for_subject(validated["scope"], subject or core.GUEST_SUBJECT_PREFIX)
    scope = html.escape(effective_scope)
    state = html.escape(validated["state"])
    disclosure = ""
    if review:
        disclosure = (
            "<p>This private Gemini review can read public product information from a US product link. "
            "It cannot read account or order details, place orders, or make payments.</p>"
        )
    if open_client:
        client_name = f"unverified app <bdi>{client_name}</bdi>"
        callback = urlsplit(validated["redirect_uri"])
        origin = html.escape(f"{callback.scheme}://{callback.netloc}")
        disclosure = (
            f"<p>This self-registered app will receive access at <b>{origin}</b>. "
            "Only approve if you recognize this site. It can search public product information. "
            "It cannot read account or order details, place orders or make payments. "
            "Apps you approve for discovery receive the same pseudonymous ID for usage limits. "
            'They can use this ID to recognize you across these apps. '
            '<a href="/oauth/discovery/apps">Manage connected apps</a></p>'
        )
    page = f"""<!doctype html><html><head><meta charset="utf-8"><title>Authorize</title></head>
<body><h2>Authorize {client_name}</h2>{disclosure}
<p><b>{client_name}</b> is requesting permission to act on your behalf for: <code>{scope}</code></p>
<form method="post" action="/oauth/authorize/decision">
  <input type="hidden" name="signed_request" value="{html.escape(signed)}">
  <input type="hidden" name="state" value="{state}">
  <button name="decision" value="approve" type="submit">Approve</button>
  <button name="decision" value="deny" type="submit">Deny</button>
</form></body></html>"""
    guarded = _admission_enabled()
    if guarded or open_client or flow.url_client(validated["client_id"]):
        response = HTMLResponse(page, headers={
            **_NO_CACHE, "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
        })
        if guarded:
            browser = _consent_cookie(request) or secrets.token_hex(32)
            digest = _consent_digest(signed, browser, request, subject)
            try:
                await admission.save_pending(digest, CONSENT_REQUEST_TTL_SECONDS)
            except Exception:
                return _admission_error()
            response.set_cookie(CONSENT_COOKIE, browser, secure=True, httponly=True,
                                samesite="lax", path="/", max_age=CONSENT_REQUEST_TTL_SECONDS)
        return response
    return HTMLResponse(page)


@router.post("/oauth/authorize/decision")
async def authorize_decision(
    request: Request,
    signed_request: str = Form(...),
    decision: str = Form(...),
    state: str = Form(""),
):
    if not _enabled():
        return _not_found()
    if refused := await _admit(request, "decision"):
        return refused
    try:
        validated = _verify_request(signed_request)
    except OAuthFlowError as e:
        return _err(e)

    # Resolve identity in priority order: a real account session wins; else (guest mode) reuse
    # this browser's existing guest subject; else mint a fresh one on approval. A guest subject
    # is minted ONLY on an explicit approve — a deny never creates one.
    subject = await resolve_buyer_subject(request)
    binding = validated.pop("_purchase_account", None)
    guarded = _admission_enabled()
    url_client = flow.url_client(validated["client_id"])
    if guarded or url_client:
        submitted = await request.form()
        if any(k not in ("signed_request", "decision", "state") or len(submitted.getlist(k)) != 1
               for k in submitted):
            return JSONResponse({"error": "invalid_request"}, status_code=400)
    if guarded:
        browser = _consent_cookie(request)
        if not browser or decision not in ("approve", "deny"):
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=_NO_CACHE)
        digest = _consent_digest(signed_request, browser, request, subject)
    # Reject a switched account before checking its reviewer eligibility. The original
    # browser and buyer may still decide the pending form.
    if binding and subject and not hmac.compare_digest(binding, _purchase_account_binding(validated, subject)):
        return JSONResponse({"error": "invalid_request"}, status_code=400, headers=_NO_CACHE)
    if url_client:
        # Approval revalidates at code issuance. Denial must also never redirect
        # to a stale callback or a registration that has since been withdrawn.
        if decision != "approve" or guarded:
            client_id = validated["client_id"]
            try:
                await flow.check_url_grant(client_id, await get_store().get_client(client_id), validated,
                                           subject=subject if isolated.gemini_client(client_id) else None)
            except OAuthFlowError as e:
                return _err(e)
    open_client = discovery.discovery_client(validated["client_id"])
    if open_client and not discovery.valid_grant(validated["client_id"], validated["resource"], validated["scope"]):
        return JSONResponse({"error": "invalid_target"}, status_code=400)
    purchase = _purchase_login_required(validated["client_id"])
    if purchase and not _discovery_target_matches(validated):
        return JSONResponse({"error": "invalid_target"}, status_code=400)
    scopes = validated["scope"].split()
    if "pivota.discovery" in scopes and (not (purchase or open_client) or scopes != ["pivota.discovery"]):
        return JSONResponse({"error": "invalid_scope"}, status_code=400)
    if not subject:
        if open_client or purchase or binding or (guarded and not core.guest_subjects_enabled()):
            # The signed POST cannot be resumed by a redirect to a GET.
            return JSONResponse({"error": "login_required"}, status_code=401)
        if not core.guest_subjects_enabled():
            return _login_redirect(request)

    # Refuse a guest form promoted mid-flow or a removed purchase client.
    if open_client or purchase or binding:
        if not (purchase or open_client) or not binding:
            return JSONResponse({"error": "invalid_request"}, status_code=400)

    if guarded:
        try:
            accepted = await admission.consume_pending(digest)
        except Exception:
            return _admission_error()
        if not accepted:
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=_NO_CACHE)

    redirect_uri = validated["redirect_uri"]
    separator = "&" if "?" in redirect_uri else "?"
    issuer = {"iss": discovery.metadata()["issuer"]} if open_client else {}
    if decision != "approve":
        if open_client:
            discovery.observe("authorize", "denied")
        q = urlencode({"error": "access_denied", "state": validated.get("state", ""), **issuer})
        return RedirectResponse(f"{redirect_uri}{separator}{q}", status_code=302)

    if not subject:
        subject = _read_guest_cookie(request) or core.new_guest_subject()
    try:
        code = await flow.issue_authorization_code(get_store(), validated=validated, subject=subject)
    except OAuthFlowError as e:
        return _err(e)
    except Exception:
        if open_client:
            return _unavailable()
        raise
    granted_scope = core.clamp_scope_for_subject(validated["scope"], subject)
    await _record_agent_consent(subject, validated["client_id"], granted_scope)
    if open_client:
        discovery.observe("authorize", "approved")
    q = urlencode({"code": code, "state": validated.get("state", ""), **issuer})
    resp = RedirectResponse(f"{redirect_uri}{separator}{q}", status_code=302, headers=_NO_CACHE)
    # Persist (or refresh) the guest cookie so the same browser keeps one stable subject.
    if core.is_guest_subject(subject):
        _set_guest_cookie(resp, subject)
    return resp


@router.post("/oauth/token")
async def token(request: Request):
    if not _enabled():
        return _not_found()
    submitted = await request.form()
    if (len(request.headers.getlist("authorization")) > 1
            or any(len(submitted.getlist(field)) > 1 for field in ("client_id", "client_secret"))):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    form = dict(submitted)
    # client auth: HTTP Basic (client_secret_basic) or body (client_secret_post)
    client_secret = form.get("client_secret")
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("basic "):
        import base64
        try:
            decoded = base64.b64decode(auth.split(" ", 1)[1], validate=True).decode("utf-8")
            cid, csec = decoded.split(":", 1)
        except ValueError:
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        # A repeated ID must name the same client. Never authenticate one form with another client's secret.
        if not cid or form.get("client_id", cid) != cid or client_secret is not None:
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        if flow.url_client(cid) and "client_id" in form:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        form["client_id"] = cid
        client_secret = csec

    if isolated.gemini_client(form.get("client_id")) and (
            ("authorization" in request.headers and not auth.lower().startswith("basic "))
            or any(not isinstance(value, str) for value in form.values())):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    open_client = discovery.discovery_client(form.get("client_id")) and bool(discovery.resource())
    if open_client and not await _registry_ready():
        return _unavailable()
    if (open_client or flow.url_client(form.get("client_id"))) and any(
            len(submitted.getlist(k)) > 1 for k in submitted):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    grant_type = str(form.get("grant_type") or "").strip()
    store = get_store()
    try:
        if grant_type == "authorization_code":
            out = await flow.exchange_authorization_code(store, params=form, client_secret=client_secret)
        elif grant_type == "refresh_token":
            out = await flow.exchange_refresh_token(store, params=form, client_secret=client_secret)
        else:
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
    except OAuthFlowError as e:
        if open_client:
            discovery.observe("token", "rejected")
        return _err(e)
    except core.McpOAuthAsError as e:
        return JSONResponse({"error": "server_error", "error_description": str(e)}, status_code=500)
    except Exception:
        if open_client:
            return _unavailable()
        raise
    if open_client:
        discovery.observe("token", "refreshed" if grant_type == "refresh_token" else "issued")
    resp = JSONResponse(out, headers=_NO_CACHE)
    return resp


def _unavailable():
    discovery.observe("registry", "unavailable")
    return JSONResponse({"error": "temporarily_unavailable"}, status_code=503,
                        headers={**_NO_CACHE, "Retry-After": "30"})


async def _registry_ready():
    if not discovery.resource():
        return False
    try:
        return isinstance(get_store(), InMemoryStore) or await registry.ready()
    except Exception:
        return False


def _revoke_proof(account, client_id, grant_id, issued):
    data = json.dumps(["disconnect-discovery", account, client_id, grant_id, issued]).encode()
    return hmac.new(_request_secret(), data, sha256).hexdigest()


@router.get("/oauth/discovery/apps")
async def discovery_apps(request: Request):
    if not discovery.resource():
        return _not_found()
    account = await resolve_buyer_subject(request)
    if not account or core.is_guest_subject(account):
        return JSONResponse({"error": "login_required"}, status_code=401, headers=_NO_CACHE)
    try:
        apps = await get_store().discovery_apps(account)
    except Exception:
        return _unavailable()
    issued = int(time.time())
    forms = []
    for app in apps:
        cid, gid = app["client_id"], app["grant_id"]
        proof = _revoke_proof(account, cid, gid, issued)
        label = html.escape(app["client_name"] or cid)
        forms.append(f"""<form action="/oauth/discovery/apps/revoke" method="post">
        <p>Unverified app <bdi>{label}</bdi> <code>{html.escape(cid)}</code></p>
        <input type="hidden" name="client_id" value="{html.escape(cid)}">
        <input type="hidden" name="grant_id" value="{html.escape(gid)}">
        <input type="hidden" name="issued" value="{issued}">
        <input type="hidden" name="proof" value="{proof}">
        <button type="submit">Disconnect</button></form>""")
    return HTMLResponse('<!doctype html><meta charset="utf-8"><title>Connected discovery apps</title>'
                        '<h1>Connected discovery apps</h1><p>Disconnecting stops renewal immediately. '
                        'Existing access expires within 15 minutes.</p>' + (''.join(forms) or '<p>No connected apps.</p>'),
                        headers={**_NO_CACHE, "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
                                 "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; "
                                                            "base-uri 'none'; form-action 'self'"})


@router.post("/oauth/discovery/apps/revoke")
async def revoke_discovery_app(request: Request, client_id: str = Form(...), grant_id: str = Form(...),
                               issued: int = Form(...), proof: str = Form(...)):
    if not discovery.resource():
        return _not_found()
    account = await resolve_buyer_subject(request)
    if (not account or core.is_guest_subject(account) or not discovery.discovery_client(client_id)
            or not 0 <= int(time.time()) - issued <= CONSENT_REQUEST_TTL_SECONDS
            or not proof.isascii() or not hmac.compare_digest(proof, _revoke_proof(account, client_id, grant_id, issued))):
        return JSONResponse({"error": "access_denied"}, status_code=403, headers=_NO_CACHE)
    try:
        await get_store().revoke_discovery(account, client_id, grant_id)
    except Exception:
        return _unavailable()
    discovery.observe("authorize", "revoked")
    return RedirectResponse("/oauth/discovery/apps", status_code=303, headers=_NO_CACHE)
