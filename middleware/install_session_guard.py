"""Keep Shopify install sessions off sensitive routes.

POST /integrations/shopify/session gives whoever completed an App Store install a 1-hour
merchant session with no users row behind it (claim `install_session: true`). It opens the
dashboard, but nothing that makes a lasting credential, moves money, reads bank details,
changes who the account belongs to, attaches another store's credentials or OAuth account, makes a lasting
contact or brand-domain claim, or deletes it. Those wait until the installer finishes
setup through /integrations/shopify/claim and signs in with their own email and password.

Pure ASGI and path-based, so a route is covered whichever auth dependency it uses. The token
is decoded only for a request on a listed route, so every other request costs one regex.
tests/test_shopify_install_session_guard.py walks the mounted routes and fails on any route
that looks sensitive and is neither listed here nor reviewed as allowed.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional, Tuple

from starlette.responses import JSONResponse

INSTALL_SESSION_REFUSAL_CODE = "INSTALL_SESSION_SETUP_REQUIRED"
INSTALL_SESSION_REFUSAL_DETAIL = (
    "Finish account setup first: add an email and password to your Pivota account to use this."
)

_ANY = None  # every method

# (methods or None for all, full-path regex). Paths are as Starlette routes them.
_RULES: Tuple[Tuple[Optional[frozenset], "re.Pattern[str]"], ...] = tuple(
    (frozenset(methods) if methods else None, re.compile(rx))
    for methods, rx in (
        # Passwords and login sessions.
        (_ANY, r"/api/auth/change-password"),
        (_ANY, r"/accounts/auth/(password/set|refresh)"),
        # Profile writes: a contact_email change there is a login-email change.
        ({"PUT", "PATCH", "POST"}, r"/merchant/profile"),
        # API keys, signing secrets, and event-collector tokens.
        (_ANY, r"/merchant/api-credentials(/.*)?"),
        (_ANY, r"/merchant/webhooks/secret(/.*)?"),
        ({"PUT", "PATCH", "POST"}, r"/merchant/webhooks/(config|test)"),
        (_ANY, r"/merchant-events/v1/(web/install-token|shopify-pixel/install-token)"),
        (_ANY, r"/merchant-events/v1/tokens/[^/]+/(revoke|renew)"),
        (_ANY, r"/merchant-events/v1/stores/[^/]+/tokens/revoke-all"),
        (_ANY, r"/api/onboarding/redeem-invite-token"),
        # Payment providers, billing, payouts and bank details.
        (_ANY, r"/merchant/integrations/psp(/.*)?"),
        (_ANY, r"/merchant/onboarding/(psp/setup|setup-psp)"),
        (_ANY, r"/merchant/psp/[^/]+/test"),
        (_ANY, r"/psps/test-connection"),
        (_ANY, r"/api/billing/(checkout-session|portal-session)"),
        (_ANY, r"/merchants/[^/]+/payouts(/.*)?"),
        (_ANY, r"/merchants/[^/]+/agents/[^/]+/bank-details"),
        # Identity documents (KYC/KYB).
        (_ANY, r"/merchant/onboarding/(kyc|kyb)(/.*)?"),
        (_ANY, r"/merchant/onboarding/(upload|document/download)/.*"),
        # Attaching other stores' credentials: connect more stores after setup.
        (_ANY, r"/integrations/[^/]+/connect(-legacy|-sync)?"),
        (_ANY, r"/merchant/integrations/store/connect"),
        # OAuth starts are the same door: each binds a third-party account (another shop, a
        # Google Search Console property) to the caller's merchant_id. Their callbacks stay
        # open: unauthenticated, and bound to the state whoever started them got.
        (_ANY, r"/integrations/[^/]+/oauth/start"),
        (_ANY, r"/api/gsc/oauth/start"),
        # Lasting contact and brand-identity claims.
        ({"POST", "PUT", "PATCH", "DELETE"}, r"/integrations/stores/support-email"),
        (_ANY, r"/api/brands/official-domains/declare"),
        # Deleting the merchant or its stores.
        ({"DELETE"}, r"/merchants/[^/]+"),
        (_ANY, r"/merchant/onboarding/delete/[^/]+"),
        (_ANY, r"/merchant/onboarding/[^/]+/delete"),
        ({"DELETE"}, r"/merchant/onboarding/[^/]+/stores/[^/]+"),
        ({"DELETE"}, r"/merchant/integrations/store/[^/]+"),
    )
)


def is_refused_for_install_session(method: str, path: str) -> bool:
    method = (method or "").upper()
    for methods, rx in _RULES:
        if methods is not None and method not in methods:
            continue
        if rx.fullmatch(path or ""):
            return True
    return False


def _bearer(headers: Iterable[Tuple[bytes, bytes]]) -> Optional[str]:
    for name, value in headers:
        if name.lower() == b"authorization":
            text = value.decode("latin-1").strip()
            scheme, _, token = text.partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
            return None
    return None


def _is_install_session(token: str) -> bool:
    """True only for a validly signed, unexpired install-session token. Anything else
    passes through to the route, whose own auth answers it as it always has."""
    from utils.auth import decode_token

    try:
        claims = decode_token(token)
    except Exception:
        return False
    return isinstance(claims, dict) and claims.get("install_session") is True


class InstallSessionGuardMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            method = scope.get("method") or ""
            if method != "OPTIONS" and is_refused_for_install_session(method, scope.get("path") or ""):
                token = _bearer(scope.get("headers") or [])
                if token and _is_install_session(token):
                    await JSONResponse(
                        {"detail": INSTALL_SESSION_REFUSAL_DETAIL, "code": INSTALL_SESSION_REFUSAL_CODE},
                        status_code=403,
                    )(scope, receive, send)
                    return
        await self.app(scope, receive, send)
