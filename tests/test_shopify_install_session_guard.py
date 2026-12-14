"""Ratchet for middleware/install_session_guard.py.

Walks every route the live app mounts. A route that looks sensitive (by path keyword, or
any DELETE) must be refused to a Shopify install session or be listed in REVIEWED_OPEN
below with a reason. A new such route fails here until someone decides which it is.
Each guard rule must also still match a mounted route, so a renamed route cannot leave
a dead rule behind.

Importing `main` inside the test, as tests/test_crawl_identity_mounted.py explains.
"""
import re

from fastapi.routing import APIRoute

from middleware.install_session_guard import _RULES, is_refused_for_install_session

_KEYWORDS = re.compile(
    r"password|api[-_]?key|credential|secret|bank|payout|billing|invite|token|refresh"
    r"|kyc|kyb|psp|profile|/delete|/users|team|member"
    r"|email|domain|connect|permission|override|owner|transfer|withdraw|capture|charge"
    r"|subscription|plan|uninstall|oauth|authorize|install|start",
    re.I,
)
# Prefixes an install session (role merchant) cannot use anyway: staff, agent, buyer,
# inbound webhooks, the MCP OAuth server (guest cookie, not a portal JWT), and the API docs.
_NOT_MERCHANT_SURFACE = re.compile(
    r"^/(employee|employees|admin|agent|agents|api/agent|internal|debug|ops|__shakeout"
    r"|accounts|buyer|webhooks|psp/webhook|oauth|\.well-known|docs|redoc|openapi\.json)(/|$)"
)

# (method, path): why an install session may use it.
REVIEWED_OPEN = {
    ("POST", "/api/auth/forgot-password"): "unauthenticated by design; mails a users row",
    ("POST", "/api/auth/reset-password"): "unauthenticated by design; needs the mailed token",
    ("DELETE", "/api/merchant-center/audit/url-readiness/{run_id}/share"): "stops sharing a report",
    ("GET", "/api/public/audit-share/{token}"): "public share link",
    ("DELETE", "/merchants/{merchant_id}/commission/offers/{offer_id}"): "the merchant's own offers",
    ("GET", "/merchant/profile"): "read only",
    ("GET", "/merchant/{merchant_id}/psps"): "returns configured flags, not keys",
    ("POST", "/merchant/readiness/actions/refresh"): "recomputes readiness",
    ("DELETE", "/merchant/readiness/source-data-decisions/{reason_code}/{platform}/{platform_product_id}"): "catalog review",
    ("GET", "/merchant/psps/{psp_id}/metrics"): "metrics",
    ("GET", "/merchant/psps/metrics/all"): "metrics",
    ("GET", "/psps/all"): "list without keys",
    ("GET", "/security/api-keys"): "admin roles only",
    ("GET", "/api/psp/overview"): "employee only",
    ("GET", "/api/psp/{psp_id}/detail"): "employee only",
    ("POST", "/api/psp/{psp_id}/sync"): "employee only",
    ("GET", "/api/psp/{psp_id}/config"): "employee only",
    ("GET", "/api/dashboard/psps"): "dashboard read",
    ("DELETE", "/api/demo/clear"): "admin/operator only",
    ("GET", "/integrations/shopify/token/diagnostic"): "returns status codes and scopes, no token",
    ("GET", "/merchant-events/v1/tokens"): "token metadata only",
    ("GET", "/merchant-events/v1/tokens/expiring"): "token metadata only",
    ("DELETE", "/photos"): "not a merchant account action",
    ("GET", "/api/billing/me/current-period"): "read only",
    ("GET", "/api/billing/me/statements"): "read only",
    ("GET", "/api/billing/plans"): "public plan list",
    ("POST", "/orders/{order_id}/refund-observability/refresh"): "recomputes a view",
    ("DELETE", "/merchant/products/{product_id}"): "the merchant's own catalog, normal dashboard work",
    ("GET", "/integrations/stores/support-email"): "read only",
    ("POST", "/integrations/shopify/connect-employee"): "EMPLOYEE_STAFF_ROLES only",
    ("POST", "/integrations/wix/connect-employee"): "EMPLOYEE_STAFF_ROLES only",
    ("POST", "/mcp/test-connection"): "EMPLOYEE_STAFF_ROLES only",
    ("POST", "/api/operations/send-welcome-email"): "needs the MANAGE_OPERATIONS permission",
    ("GET", "/platform-connectors/analytics"): "EMPLOYEE_STAFF_ROLES only",
    ("GET", "/platform-connectors/logs"): "EMPLOYEE_STAFF_ROLES only",
    ("GET", "/platform-connectors/merchants"): "EMPLOYEE_STAFF_ROLES only",
    ("GET", "/platform-connectors/status"): "EMPLOYEE_STAFF_ROLES only",
    ("POST", "/platform-connectors/sync-all"): "EMPLOYEE_STAFF_ROLES only",
    ("POST", "/platform-connectors/test-connection"): "EMPLOYEE_STAFF_ROLES only",
    ("POST", "/platform-connectors/test/{merchant_id}"): "tests the caller's own merchant connection (assert_merchant_scope)",
    ("POST", "/v1/catalog/connectors/shopify/webhooks"): "writes only the caller's own catalog (_require_catalog_scope)",
    ("GET", "/integrations/shopify/install"): "the unauthenticated App Store entry: Shopify calls it with no Pivota JWT",
    ("GET", "/integrations/shopify/oauth/callback"): "unauthenticated; bound to the OAuth state its starter got",
    ("GET", "/integrations/wix/oauth/callback"): "unauthenticated stub (501)",
    ("GET", "/integrations/cafe24/oauth/callback"): "unauthenticated; bound to its signed state",
    ("GET", "/api/gsc/oauth/callback"): "unauthenticated; bound to its signed state (_verify_state)",
    ("GET", "/api/gsc/oauth/status"): "read only",
    ("POST", "/api/agent-center/bd/cold-start-audit"): "get_current_employee",
    ("POST", "/api/agent-center/bd/cold-start-audit/export"): "get_current_employee",
    ("POST", "/api/merchant-center/audit/actions/start"): "starts a dashboard audit action on the caller's own merchant",
}
# Also named in review and outside the walk above, by prefix: the routing-governance writes
# (/employee/routing/policies/..., /employee/routing/agents/{id}/override-permission) need
# get_current_employee; DELETE /agents/{id}/routing/policies/{id} needs assert_agent_scope (a
# merchant token has no agent_id); /internal/reviews/v1/invitation/send-email-from-order needs
# the X-Internal-Key header.


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def test_every_sensitive_looking_route_is_refused_or_reviewed():
    import main

    unreviewed = []
    for route in main.app.routes:
        if not isinstance(route, APIRoute) or _NOT_MERCHANT_SURFACE.match(route.path):
            continue
        for method in sorted(route.methods):
            if not (_KEYWORDS.search(route.path) or method == "DELETE"):
                continue
            if is_refused_for_install_session(method, _concrete(route.path)):
                continue
            if (method, route.path) not in REVIEWED_OPEN:
                unreviewed.append(f"{method} {route.path}")
    assert unreviewed == [], (
        "Sensitive-looking routes an install session can reach. Refuse them in "
        "middleware/install_session_guard.py or add them to REVIEWED_OPEN with a reason: "
        + ", ".join(unreviewed)
    )


def test_every_guard_rule_matches_a_mounted_route():
    import main

    mounted = [
        (method, _concrete(route.path))
        for route in main.app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    ]
    dead = [
        rx.pattern
        for methods, rx in _RULES
        if not any((methods is None or m in methods) and rx.fullmatch(p) for m, p in mounted)
    ]
    assert dead == []


def test_reviewed_open_has_no_stale_entries():
    import main

    mounted = {
        (method, route.path)
        for route in main.app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    assert sorted(set(REVIEWED_OPEN) - mounted) == []


def test_guard_is_mounted_on_the_app():
    import main

    from middleware.install_session_guard import InstallSessionGuardMiddleware

    assert any(m.cls is InstallSessionGuardMiddleware for m in main.app.user_middleware)
