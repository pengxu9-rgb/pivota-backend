"""Check gateway wiring separately so the shared Postgres process never imports main."""

from utils.gateway_oidc_auth import require_admin_or_gateway_identity


def test_main_mounts_the_verdict_route_with_gateway_auth():
    import main

    path = "/internal/seller-proof/verdicts"
    mounted, = [r for r in main.app.routes if getattr(r, "path", None) == path]
    assert mounted.methods == {"POST"}
    assert mounted.dependant.dependencies[0].call is require_admin_or_gateway_identity
