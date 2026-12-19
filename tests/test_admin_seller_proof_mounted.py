"""Check app wiring separately so the shared Postgres process never imports main."""

from routes import admin_seller_proof as route


def test_main_mounts_both_admin_routes_behind_the_flag_and_role():
    import main

    mounted = [r for r in main.app.routes if getattr(r, "path", "").startswith(route.PREFIX)]
    assert {(r.path, tuple(r.methods)) for r in mounted} == {(route.PREFIX, ("GET",)), (route.PREFIX + "/lift", ("POST",))}
    for endpoint in mounted:
        assert [d.call for d in endpoint.dependant.dependencies][:2] == [route._require_enabled, route.require_admin]
