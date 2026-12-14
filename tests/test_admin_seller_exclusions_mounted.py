"""The live app mounts the seller exclusion router, every route behind the dial and then require_admin.

Top-level, like tests/test_admin_merchant_is_test_mounted.py, for the reason tests/test_admin_retailer_ingest_mounted.py
gives.
"""
from routes import admin_seller_exclusions as module
from utils.auth import require_admin, require_admin_or_key

PATHS = {
    ("/admin/seller-exclusions/dry-run", ("POST",)),
    ("/admin/seller-exclusions", ("POST",)),
    ("/admin/seller-exclusions/{record_id}/lift", ("POST",)),
}


def test_main_mounts_the_router_behind_the_dial_and_the_guard():
    import main

    ours = {(r.path, tuple(sorted(r.methods))) for r in module.router.routes}
    assert ours == PATHS
    mounted = [r for r in main.app.routes if getattr(r, "path", "").startswith(module.PREFIX)]
    assert {(r.path, tuple(sorted(r.methods))) for r in mounted} == PATHS
    for route in mounted:
        calls = [d.call for d in route.dependant.dependencies]
        assert calls[:2] == [module._require_enabled, require_admin], route.path
        assert require_admin_or_key not in calls, route.path
