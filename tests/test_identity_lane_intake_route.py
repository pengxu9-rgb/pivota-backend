"""`/internal/identity/v1/lane-intake` and `/lane-pointers` (routes/identity_lane_intake.py), through the real app.

The real get_agent_context and the real service-caller check (only the key/agent lookups and the
rate/quota counters are stubbed, as in tests/test_agent_internal_merchant_facts.py), and the real store
on the test SQLite database. No socket is opened and no model is called: the route never fetches
anything. Fixtures name no real store, brand or person: domains are `.invalid`.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

import httpx
import pytest

import routes.agent_auth as agent_auth
from db import identity_lane_memberships as store
from db.database import database
from main import app
from routes import identity_lane_intake as route
from tests.test_identity_lane_memberships import create_table

REAL_DIRECTORY = store.verified_seller_domains

FLAG = route.FLAG
INTAKE = route.INTAKE_PATH
POINTERS = route.POINTERS_PATH

GATEWAY_KEY = "ak_live_" + "1d" * 32
PARTNER_KEY = "ak_live_" + "6e" * 32
GATEWAY_AGENT = "agent_gateway_lane_intake_test"
PARTNER_AGENT = "agent_lane_intake_partner"
AGENTS: Dict[str, Dict[str, Any]] = {
    GATEWAY_AGENT: {"agent_id": GATEWAY_AGENT, "agent_name": "Gateway", "is_active": True},
    PARTNER_AGENT: {"agent_id": PARTNER_AGENT, "agent_name": "Partner", "is_active": True},
}
KEYS = {GATEWAY_KEY: GATEWAY_AGENT, PARTNER_KEY: PARTNER_AGENT}

FP_A, FP_B, FP_C = "a" * 64, "b" * 64, "c" * 64
ANCHOR_KEY = "ext:test:serum-30ml"
PARTNER_FP = "d" * 64
REQUEST_ID = "req_lane_test_0001"
CATALOG_FOUND_FLAG = route.CATALOG_FOUND_FLAG
VERSIONS = {"judge_version": "lj.v3", "matcher_model": "model-m-2", "sceptic_model": "model-s-2",
            "matcher_prompt_version": "p3", "sceptic_prompt_version": "p3"}


def judged(**over: Any) -> Dict[str, Any]:
    base = {
        "source": "shopify_door",
        "found_by": "door_search",
        "seller_domain": "seller-a.invalid",
        "store_product_id": "1001",
        "store_variant_id": "2001",
        "verdict": "confirmed",
        "grain": "variant",
        "fields": ["brand", "line", "size"],
        "judge_version": "lj.v2",
        "models": {"matcher": "model-m-1", "sceptic": "model-s-1"},
        "prompt_versions": {"matcher": "p2", "sceptic": "p2"},
        "input_fingerprint": FP_A,
    }
    base.update(over)
    return base


def not_shown(reason: str = "disagreed", **over: Any) -> Dict[str, Any]:
    return judged(verdict="not_shown", grain=None, fields=[], not_shown_reason=reason, **over)


def with_version(version: str, **over: Any) -> Dict[str, Any]:
    """A judged pair with ONE of the five versions changed (models and prompts sit in their objects)."""
    body = judged(**over)
    value = VERSIONS[version]
    if version == "judge_version":
        body["judge_version"] = value
    elif version.endswith("_model"):
        body["models"] = {**body["models"], version.split("_")[0]: value}
    else:
        body["prompt_versions"] = {**body["prompt_versions"], version.split("_")[0]: value}
    return body


def intake(*pairs: Dict[str, Any], anchor: Optional[Dict[str, Any]] = None, **over: Any) -> Dict[str, Any]:
    body = {"request_id": REQUEST_ID, "market": "US",
            "anchor": anchor if anchor is not None else {"product_key": ANCHOR_KEY},
            "pairs": list(pairs) if pairs else [judged()]}
    body.update(over)
    return body


def cand(domain: str = "seller-a.invalid", product: str = "1001", variant: str = "2001") -> Dict[str, str]:
    return {"seller_domain": domain, "store_product_id": product, "store_variant_id": variant}


def pointers_body(anchor: Optional[Dict[str, Any]] = None, candidates=None, **over: Any) -> Dict[str, Any]:
    body = {"market": "US", "anchor": anchor if anchor is not None else {"product_key": ANCHOR_KEY},
            "candidates": [cand()] if candidates is None else candidates}
    body.update(over)
    return body


#: Seller domains our fake directory does NOT hold. Everything else a test names is held.
UNVERIFIED = {"stranger.invalid"}


directory_calls: list = []
directory_answer: list = []  # [a set, or None for an unreadable directory] overrides the fake's answer


@pytest.fixture()
async def world(monkeypatch: pytest.MonkeyPatch):
    async def get_agent_by_key(api_key, metrics_out=None):
        agent_id = KEYS.get(api_key)
        return dict(AGENTS[agent_id]) if agent_id else None

    async def rate(agent_id, rate_limit=None):
        return True, 1, 60

    async def quota(agent_id, daily_quota=None):
        return True, 1, 1000

    async def stats(agent_id, increment_requests=1, **_):
        return None

    monkeypatch.setattr(agent_auth, "get_agent_by_key", get_agent_by_key)
    monkeypatch.setattr(agent_auth, "check_rate_limit", rate)
    monkeypatch.setattr(agent_auth, "check_daily_quota", quota)
    monkeypatch.setattr(agent_auth, "update_agent_stats", stats)
    monkeypatch.setenv("ISSUING_ASSERTION_VOUCHER_AGENT_IDS", GATEWAY_AGENT)
    monkeypatch.setenv(FLAG, "on")
    monkeypatch.delenv(CATALOG_FOUND_FLAG, raising=False)
    # The directory read is the store's own (tests/test_identity_lane_memberships.py runs it on both
    # dialects; one test below runs it through the route). Here it holds every domain but UNVERIFIED, and
    # counts its calls.
    directory_calls.clear()
    directory_answer.clear()

    async def directory(domains):
        directory_calls.append(sorted(domains))
        if directory_answer:
            return directory_answer[0]
        return set(domains) - UNVERIFIED

    monkeypatch.setattr(store, "verified_seller_domains", directory)
    if not database.is_connected:
        await database.connect()
    await create_table()
    await database.execute(f"DELETE FROM {store.TABLE}")
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        await create_table()
        await database.execute(f"DELETE FROM {store.TABLE}")


async def post(client, path: str, body: Any, *, key: Optional[str] = GATEWAY_KEY, raw: Optional[bytes] = None,
               **headers: str):
    out = {"Content-Type": "application/json", **headers}
    if key is not None:
        out["X-API-Key"] = key
    return await client.post(path, content=raw if raw is not None else json.dumps(body).encode(), headers=out)


def refusal(res) -> Dict[str, Any]:
    """What the route answered. The app's error middleware wraps a 4xx ({"detail": {...}, ...}); the
    route's own content is `detail` when the wrapper keeps it."""
    body = res.json()
    return body["detail"] if isinstance(body, dict) and isinstance(body.get("detail"), dict) else body


async def _rows() -> int:
    return int(await database.fetch_val(f"SELECT COUNT(*) FROM {store.TABLE}"))


async def _status(domain: str = "seller-a.invalid") -> Optional[str]:
    return await database.fetch_val(f"SELECT status FROM {store.TABLE} WHERE seller_domain = :d", {"d": domain})


def _store_must_not_be_touched(monkeypatch) -> None:
    async def untouchable(*_a, **_k):
        raise AssertionError("the store was called")

    monkeypatch.setattr(store, "record_pair", untouchable)
    monkeypatch.setattr(store, "read_pointers", untouchable)
    monkeypatch.setattr(store, "read_lane", untouchable)
    monkeypatch.setattr(store, "verified_seller_domains", untouchable)


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture()
def lines():
    handler = _Lines()
    log = logging.getLogger(route.__name__)
    old = log.level
    log.setLevel(logging.DEBUG)
    log.addHandler(handler)
    try:
        yield handler.lines
    finally:
        log.removeHandler(handler)
        log.setLevel(old)


# ── registration, switch, auth ───────────────────────────────────────────────────────────────


def test_both_paths_are_registered_post_only_behind_the_dark_gate_and_the_auth_dependency():
    for path in (INTAKE, POINTERS):
        routes = [r for r in app.routes if getattr(r, "path", None) == path and "POST" in r.methods]
        assert {m for r in routes for m in r.methods} == {"POST"}, path
        others = [r for r in app.routes if getattr(r, "path", None) == path and "POST" not in r.methods]
        assert [r.endpoint for r in others] == [route._no_other_method], "every other method is the 404"
        calls = [d.call for r in routes for d in r.dependant.dependencies]
        assert calls[0] is route._dark_unless_enabled, "the switch runs first"
        assert agent_auth.get_agent_context in calls


@pytest.mark.parametrize("value", [None, "", "off", "OFF", "1", "true", "enabled", "serve"])
async def test_off_is_404_for_everyone_before_auth_and_touches_no_store(world, monkeypatch, value):
    if value is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, value)
    _store_must_not_be_touched(monkeypatch)
    for path, body in ((INTAKE, intake()), (POINTERS, pointers_body())):
        for key in (GATEWAY_KEY, PARTNER_KEY, None):
            res = await post(world, path, body, key=key)
            assert res.status_code == 404, (path, key, res.text)
        res = await post(world, path, None, raw=b"{not json")
        assert res.status_code == 404


async def _unknown_path_404(world):
    return await post(world, f"{route.PREFIX}/no-such-path-0f3a", intake())


@pytest.mark.parametrize("mode", ["off", "on"])
async def test_dark_and_other_methods_are_the_unknown_path_404_byte_for_byte(world, monkeypatch, mode):
    monkeypatch.setenv(FLAG, mode)
    unknown = await _unknown_path_404(world)
    assert unknown.status_code == 404
    answers = []
    if mode == "off":
        for path in (INTAKE, POINTERS):
            answers.append(await post(world, path, intake()))
    for path in (INTAKE, POINTERS):
        for method in ("GET", "PUT", "DELETE", "PATCH"):
            answers.append(await world.request(method, path, headers={"X-API-Key": GATEWAY_KEY}))
    def same(res):
        """The body, without the per-request metadata (a timestamp and a request id) every answer carries."""
        body = res.json()
        meta = body.pop("metadata", None)
        return body, sorted(meta) if isinstance(meta, dict) else meta

    for res in answers:
        assert (res.status_code, same(res)) == (unknown.status_code, same(unknown)), res.request.method
        assert res.headers.get("content-type") == unknown.headers.get("content-type")


async def test_the_switch_is_read_per_call(world, monkeypatch):
    assert (await post(world, INTAKE, intake())).json()["mode"] == "on"
    monkeypatch.setenv(FLAG, "off")
    assert (await post(world, INTAKE, intake())).status_code == 404
    monkeypatch.setenv(FLAG, " Shadow ")
    assert (await post(world, INTAKE, intake())).json()["mode"] == "shadow"
    monkeypatch.setenv(FLAG, "ON")
    assert (await post(world, INTAKE, intake())).json()["mode"] == "on"


@pytest.mark.parametrize("path", [INTAKE, POINTERS])
async def test_no_key_is_401_and_a_partner_key_is_403(world, monkeypatch, path):
    _store_must_not_be_touched(monkeypatch)
    body = intake() if path == INTAKE else pointers_body()
    assert (await post(world, path, body, key=None)).status_code == 401
    res = await post(world, path, body, key=PARTNER_KEY)
    assert (res.status_code, refusal(res)) == (403, {"error": "service_caller_required"})
    res = await post(world, path, body, key="ak_live_" + "99" * 32)
    assert res.status_code in (401, 403)


# ── the intake, on ───────────────────────────────────────────────────────────────────────────


async def test_on_a_door_pair_is_kept(world):
    res = await post(world, INTAKE, intake())
    assert res.status_code == 200
    assert res.json() == {"mode": "on", "written": True, "counts": {"inserted": 1},
                          "pairs": [{"index": 0, "outcome": "inserted"}]}
    row = await database.fetch_one(f"SELECT * FROM {store.TABLE}")
    assert (row["anchor_kind"], row["anchor_key"], row["seller_domain"], row["store_product_id"],
            row["store_variant_id"], row["market"], row["verdict"]) == (
        "product_key", ANCHOR_KEY, "seller-a.invalid", "1001", "2001", "US", "confirmed")


async def test_a_catalog_pair_is_refused_per_pair_and_counted(world, monkeypatch):
    calls = []
    real = store.record_pair

    async def spy(p):
        calls.append(p)
        return await real(p)

    monkeypatch.setattr(store, "record_pair", spy)
    res = await post(world, INTAKE, intake(
        judged(source="shopify_global_catalog", seller_domain="seller-c.invalid"),
        judged(seller_domain="seller-a.invalid"),
        not_shown("veto", source="shopify_global_catalog", seller_domain="seller-d.invalid"),
    ))
    body = res.json()
    assert res.status_code == 200
    assert body["counts"] == {"catalog_not_kept": 2, "inserted": 1}
    assert [p["outcome"] for p in body["pairs"]] == ["catalog_not_kept", "inserted", "catalog_not_kept"]
    assert [c.seller_domain for c in calls] == ["seller-a.invalid"], "the catalog pairs never reach the store"
    assert await _rows() == 1 and await _status("seller-c.invalid") is None


async def test_only_catalog_pairs_write_nothing(world):
    res = await post(world, INTAKE, intake(judged(source="shopify_global_catalog")))
    assert res.json()["written"] is False and res.json()["counts"] == {"catalog_not_kept": 1}
    assert await _rows() == 0


async def test_a_partner_anchor_fingerprint_is_an_anchor(world):
    res = await post(world, INTAKE, intake(anchor={"partner_anchor_fingerprint": PARTNER_FP}))
    assert res.json()["counts"] == {"inserted": 1}
    row = await database.fetch_one(f"SELECT anchor_kind, anchor_key FROM {store.TABLE}")
    assert (row["anchor_kind"], row["anchor_key"]) == ("partner_anchor", PARTNER_FP)


async def test_shopify_gids_are_kept_as_their_bare_numbers(world):
    res = await post(world, INTAKE, intake(judged(store_product_id="gid://shopify/Product/1001",
                                                  store_variant_id="gid://shopify/ProductVariant/2001")))
    assert res.json()["counts"] == {"inserted": 1}
    assert (await post(world, INTAKE, intake())).json()["counts"] == {"updated": 1}, "the bare ids are the same key"
    row = await database.fetch_one(f"SELECT store_product_id, store_variant_id, COUNT(*) AS n FROM {store.TABLE} "
                                   "GROUP BY store_product_id, store_variant_id")
    assert (row["store_product_id"], row["store_variant_id"], row["n"]) == ("1001", "2001", 1)


@pytest.mark.parametrize("domain", ["shop.seller-a.invalid", "www.seller-a.invalid", "Seller-A.invalid",
                                    "https://seller-a.invalid", "seller-a.invalid/p/1", "seller-a.invalid:443",
                                    "10.0.0.1", "invalid", "co.uk", "seller a.invalid"])
async def test_a_seller_domain_that_is_not_a_bare_registrable_domain_is_refused_not_repaired(world, domain):
    res = await post(world, INTAKE, intake(judged(seller_domain=domain), judged(seller_domain="seller-b.invalid")))
    assert res.status_code == 200
    assert [p["outcome"] for p in res.json()["pairs"]] == ["seller_domain_refused", "inserted"]
    assert await _rows() == 1 and await _status("seller-b.invalid") == "active"


async def test_a_store_on_a_shared_platform_is_its_own_registrable_domain(world):
    res = await post(world, INTAKE, intake(judged(seller_domain="seller-e.myshopify.com")))
    assert res.json()["counts"] == {"inserted": 1}


async def test_one_model_in_both_roles_is_refused(world):
    res = await post(world, INTAKE, intake(judged(models={"matcher": "model-m-1", "sceptic": "model-m-1"})))
    assert res.json()["counts"] == {"one_model": 1} and await _rows() == 0


async def test_a_disagreement_only_reverts(world):
    res = await post(world, INTAKE, intake(not_shown("disagreed")))
    assert res.json()["counts"] == {"not_shown_no_row": 1} and res.json()["written"] is False
    assert await _rows() == 0
    await post(world, INTAKE, intake())
    res = await post(world, INTAKE, intake(not_shown("disagreed", input_fingerprint=FP_B)))
    assert res.json()["counts"] == {"reverted": 1} and res.json()["written"] is True
    assert await _rows() == 1 and await _status() == "reverted"
    row = await database.fetch_one(f"SELECT reverted_reason, reverted_fingerprint FROM {store.TABLE}")
    assert (row["reverted_reason"], row["reverted_fingerprint"]) == ("disagreed", FP_B)


async def test_a_veto_on_first_sight_is_kept_reverted_and_listed_as_blocked(world):
    res = await post(world, INTAKE, intake(not_shown("veto", input_fingerprint=FP_B)))
    assert res.json()["counts"] == {"inserted_reverted": 1} and res.json()["written"] is True
    assert await _status() == "reverted"
    res = await post(world, POINTERS, pointers_body())
    assert res.json() == {"mode": "on", "pointers": [], "blocked": [cand()]}


@pytest.mark.parametrize("seed", ["none", "active"])
async def test_not_run_writes_nothing(world, seed):
    if seed == "active":
        await post(world, INTAKE, intake())
    res = await post(world, INTAKE, intake(not_shown("not_run", input_fingerprint=FP_B)))
    assert res.json()["counts"] == {"not_run_kept": 1} and res.json()["written"] is False
    assert await _status() == (None if seed == "none" else "active")


async def test_a_second_not_shown_keeps_the_first_cause(world):
    await post(world, INTAKE, intake())
    await post(world, INTAKE, intake(not_shown("disagreed", input_fingerprint=FP_B)))
    res = await post(world, INTAKE, intake(not_shown("veto", input_fingerprint=FP_C)))
    assert res.json()["counts"] == {"already_reverted": 1} and res.json()["written"] is False
    row = await database.fetch_one(f"SELECT reverted_reason, reverted_fingerprint FROM {store.TABLE}")
    assert (row["reverted_reason"], row["reverted_fingerprint"]) == ("disagreed", FP_B)


async def _reverted_on_b(world) -> None:
    await post(world, INTAKE, intake())
    await post(world, INTAKE, intake(not_shown("disagreed", input_fingerprint=FP_B)))
    assert await _status() == "reverted"


async def test_through_the_route_a_new_fingerprint_under_the_same_versions_is_blocked(world):
    await _reverted_on_b(world)
    for fp in (FP_C, FP_A):  # a new one, and back to the old kept one
        res = await post(world, INTAKE, intake(judged(input_fingerprint=fp)))
        assert res.json()["counts"] == {"blocked_reverted": 1} and res.json()["written"] is False, fp
    assert await _status() == "reverted"


@pytest.mark.parametrize("version", sorted(VERSIONS))
async def test_through_the_route_the_same_fingerprint_with_a_changed_version_is_blocked(world, version):
    await _reverted_on_b(world)
    res = await post(world, INTAKE, intake(with_version(version, input_fingerprint=FP_B)))
    assert res.json()["counts"] == {"blocked_reverted": 1}
    assert await _status() == "reverted"


@pytest.mark.parametrize("version", sorted(VERSIONS))
async def test_through_the_route_a_new_fingerprint_with_one_changed_version_reactivates(world, version):
    await _reverted_on_b(world)
    res = await post(world, INTAKE, intake(with_version(version, input_fingerprint=FP_C)))
    assert res.json()["counts"] == {"reactivated": 1} and res.json()["written"] is True
    assert await _status() == "active"
    res = await post(world, POINTERS, pointers_body())
    assert [p["seller_domain"] for p in res.json()["pointers"]] == ["seller-a.invalid"]
    assert res.json()["blocked"] == []


# ── sellers the platform catalog found ───────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "off", "1", "true", "shadow"])
async def test_a_seller_the_catalog_found_is_not_kept_while_the_sub_switch_is_off(world, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv(CATALOG_FOUND_FLAG, value)
    res = await post(world, INTAKE, intake(judged(found_by="catalog"), judged(seller_domain="seller-b.invalid"),
                                           not_shown("veto", found_by="catalog", seller_domain="seller-c.invalid")))
    assert [p["outcome"] for p in res.json()["pairs"]] == ["catalog_found_not_kept", "inserted", "catalog_found_not_kept"]
    assert await _rows() == 1 and await _status("seller-b.invalid") == "active"


@pytest.mark.parametrize("reason", ["veto", "disagreed"])
async def test_with_the_sub_switch_off_a_catalog_found_judgement_still_reverts_an_existing_row(world, reason):
    """Kept through a door search, then judged not shown on a pair the catalog found: the revert lands,
    the cause is the judgement's, nothing else of the row moves, and the pointer is no longer served."""
    assert (await post(world, INTAKE, intake(judged(found_by="door_search")))).json()["counts"] == {"inserted": 1}
    res = await post(world, INTAKE, intake(not_shown(reason, found_by="catalog", input_fingerprint=FP_B)))
    assert res.json()["counts"] == {"reverted": 1} and res.json()["written"] is True
    row = await database.fetch_one(f"SELECT status, found_by, verdict, reverted_reason, reverted_fingerprint "
                                   f"FROM {store.TABLE}")
    assert (row["status"], row["found_by"], row["verdict"], row["reverted_reason"], row["reverted_fingerprint"]) == (
        "reverted", "door_search", "confirmed", reason, FP_B)
    res = await post(world, POINTERS, pointers_body())
    assert res.json()["pointers"] == [] and res.json()["blocked"] == [cand()]


@pytest.mark.parametrize("reason", ["veto", "disagreed"])
async def test_with_the_sub_switch_off_a_catalog_found_judgement_never_inserts(world, reason):
    res = await post(world, INTAKE, intake(not_shown(reason, found_by="catalog")))
    assert res.json()["counts"] == {"catalog_found_not_kept": 1} and res.json()["written"] is False
    assert await _rows() == 0


async def test_with_the_sub_switch_off_catalog_found_pointers_are_not_served_but_still_block(world, monkeypatch):
    monkeypatch.setenv(CATALOG_FOUND_FLAG, "on")
    await post(world, INTAKE, intake(judged(found_by="catalog"), judged(seller_domain="seller-b.invalid"),
                                     not_shown("veto", found_by="catalog", seller_domain="seller-c.invalid")))
    asked = [cand(), cand("seller-b.invalid"), cand("seller-c.invalid")]
    on = (await post(world, POINTERS, pointers_body(candidates=asked))).json()
    assert sorted(p["seller_domain"] for p in on["pointers"]) == ["seller-a.invalid", "seller-b.invalid"]
    monkeypatch.setenv(CATALOG_FOUND_FLAG, "off")  # the operator's yes withdrawn: read per call
    off = (await post(world, POINTERS, pointers_body(candidates=asked))).json()
    assert [p["seller_domain"] for p in off["pointers"]] == ["seller-b.invalid"]
    assert off["blocked"] == on["blocked"] == [cand("seller-c.invalid")]


async def test_a_seller_the_catalog_found_is_kept_with_the_sub_switch_on_read_per_call(world, monkeypatch):
    monkeypatch.setenv(CATALOG_FOUND_FLAG, " ON ")
    res = await post(world, INTAKE, intake(judged(found_by="catalog")))
    assert res.json()["counts"] == {"inserted": 1}
    assert await database.fetch_val(f"SELECT found_by FROM {store.TABLE}") == "catalog"
    monkeypatch.setenv(CATALOG_FOUND_FLAG, "off")
    res = await post(world, INTAKE, intake(judged(found_by="catalog", seller_domain="seller-b.invalid")))
    assert res.json()["counts"] == {"catalog_found_not_kept": 1}


async def test_the_catalog_source_is_refused_even_with_the_sub_switch_on(world, monkeypatch):
    monkeypatch.setenv(CATALOG_FOUND_FLAG, "on")
    res = await post(world, INTAKE, intake(judged(source="shopify_global_catalog", found_by="catalog")))
    assert res.json()["counts"] == {"catalog_not_kept": 1} and await _rows() == 0


# ── found_by = door_search is verified against our own merchant directory ────────────────────


async def test_an_unverified_door_search_claim_keeps_nothing(world):
    res = await post(world, INTAKE, intake(judged(seller_domain="stranger.invalid"), judged()))
    assert [p["outcome"] for p in res.json()["pairs"]] == ["found_by_unverified", "inserted"]
    assert await _status("stranger.invalid") is None


@pytest.mark.parametrize("reason", ["veto", "disagreed"])
async def test_an_unverified_door_search_judgement_still_reverts_an_existing_row(world, monkeypatch, reason):
    monkeypatch.setenv(CATALOG_FOUND_FLAG, "on")
    await post(world, INTAKE, intake(judged(seller_domain="stranger.invalid", found_by="catalog")))
    assert await _status("stranger.invalid") == "active"
    res = await post(world, INTAKE, intake(not_shown(reason, seller_domain="stranger.invalid", input_fingerprint=FP_B)))
    assert res.json()["counts"] == {"reverted": 1}
    assert await _status("stranger.invalid") == "reverted"
    res = await post(world, INTAKE, intake(not_shown(reason, seller_domain="stranger.invalid",
                                                     store_variant_id="2002")))
    assert res.json()["counts"] == {"found_by_unverified": 1}, "and it never inserts"


async def test_an_unreadable_directory_fails_closed_for_kept_verdicts_only(world):
    await post(world, INTAKE, intake())
    directory_answer.append(None)
    res = await post(world, INTAKE, intake(judged(seller_domain="seller-b.invalid"),
                                           not_shown("disagreed", input_fingerprint=FP_B)))
    assert [p["outcome"] for p in res.json()["pairs"]] == ["found_by_unverified", "reverted"]


async def test_the_directory_is_read_once_per_call_and_only_for_door_search_pairs(world, monkeypatch):
    monkeypatch.setenv(CATALOG_FOUND_FLAG, "on")
    await post(world, INTAKE, intake(judged(), judged(seller_domain="seller-b.invalid"),
                                     judged(seller_domain="seller-b.invalid", store_variant_id="2002"),
                                     judged(found_by="catalog", seller_domain="seller-c.invalid"),
                                     judged(source="shopify_global_catalog", seller_domain="seller-d.invalid"),
                                     judged(seller_domain="shop.seller-e.invalid")))
    assert directory_calls == [["seller-a.invalid", "seller-b.invalid"]]
    await post(world, INTAKE, intake(judged(found_by="catalog")))
    assert len(directory_calls) == 1, "no door_search pair, no read"


async def test_the_real_directory_read_through_the_route(world, monkeypatch):
    """The store's own read, against the two directory tables, through the route."""
    from tests.schema_guard_tables import schema_guard_tables

    monkeypatch.setattr(store, "verified_seller_domains", REAL_DIRECTORY)
    async with schema_guard_tables(required=["tierb_cart_link_eligibility", "merchant_purchasability"]):
        if not database.is_connected:
            await database.connect()
        for d in ("shop.held-a.invalid",):
            await database.execute("DELETE FROM tierb_cart_link_eligibility WHERE shop_domain = :d", {"d": d})
        await database.execute("DELETE FROM merchant_purchasability WHERE merchant_domain = 'held-b.invalid'")
        await database.execute("INSERT INTO tierb_cart_link_eligibility (shop_domain, market) VALUES ('shop.held-a.invalid', 'US')")
        await database.execute("INSERT INTO merchant_purchasability (merchant_domain, market_country, vantage) "
                               "VALUES ('held-b.invalid', 'US', 'v')")
        try:
            res = await post(world, INTAKE, intake(judged(seller_domain="held-a.invalid"),
                                                   judged(seller_domain="held-b.invalid"),
                                                   judged(seller_domain="held-c.invalid")))
            assert [p["outcome"] for p in res.json()["pairs"]] == ["inserted", "inserted", "found_by_unverified"]
        finally:
            await database.execute("DELETE FROM tierb_cart_link_eligibility WHERE shop_domain = 'shop.held-a.invalid'")
            await database.execute("DELETE FROM merchant_purchasability WHERE merchant_domain = 'held-b.invalid'")


@pytest.mark.parametrize("over", [{"store_product_id": "0123"}, {"store_variant_id": "0"},
                                  {"store_product_id": "gid://shopify/Product/0123"},
                                  {"store_variant_id": "gid://shopify/ProductVariant/02001"}])
async def test_a_store_id_with_a_leading_zero_is_refused(world, over):
    res = await post(world, INTAKE, intake(judged(**over), judged(seller_domain="seller-b.invalid")))
    assert [p["outcome"] for p in res.json()["pairs"]] == ["store_id_invalid", "inserted"]
    assert await _rows() == 1


async def test_a_missing_table_is_a_store_error_not_a_500(world):
    await database.execute(f"DROP TABLE {store.TABLE}")
    res = await post(world, INTAKE, intake())
    assert (res.status_code, res.json()["counts"], res.json()["written"]) == (200, {"store_error": 1}, False)
    res = await post(world, POINTERS, pointers_body())
    assert (res.status_code, refusal(res)) == (503, {"error": "store_unavailable"})


# ── the intake, shadow ───────────────────────────────────────────────────────────────────────


async def test_shadow_validates_classifies_and_writes_nothing(world, monkeypatch):
    monkeypatch.setenv(FLAG, "shadow")

    async def untouchable(*_a, **_k):
        raise AssertionError("shadow sent a statement")

    monkeypatch.setattr(store, "record_pair", untouchable)
    monkeypatch.setattr(store.database, "fetch_one", untouchable)
    res = await post(world, INTAKE, intake(judged(), judged(source="shopify_global_catalog"),
                                           not_shown("disagreed", seller_domain="seller-b.invalid"),
                                           not_shown("veto", seller_domain="seller-c.invalid"),
                                           not_shown("not_run", seller_domain="seller-d.invalid"),
                                           judged(found_by="catalog", seller_domain="seller-e.invalid")))
    assert res.status_code == 200
    assert res.json() == {"mode": "shadow", "written": False,
                          "counts": {"catalog_found_not_kept": 1, "catalog_not_kept": 1, "not_run_kept": 1,
                                     "would_keep": 1, "would_revert_if_present": 1, "would_revert_or_keep_veto": 1},
                          "pairs": [{"index": 0, "outcome": "would_keep"}, {"index": 1, "outcome": "catalog_not_kept"},
                                    {"index": 2, "outcome": "would_revert_if_present"},
                                    {"index": 3, "outcome": "would_revert_or_keep_veto"},
                                    {"index": 4, "outcome": "not_run_kept"},
                                    {"index": 5, "outcome": "catalog_found_not_kept"}]}
    monkeypatch.undo()


async def test_shadow_still_refuses_a_bad_body(world, monkeypatch):
    monkeypatch.setenv(FLAG, "shadow")
    res = await post(world, INTAKE, intake(judged(title="x")))
    assert res.status_code == 400
    assert await _rows() == 0


# ── the body: strict, capped, no text ───────────────────────────────────────────────────────


@pytest.mark.parametrize("member", ["title", "price", "url", "image_url", "description", "variant_title",
                                    "currency", "availability", "note"])
async def test_an_unknown_member_in_a_pair_is_400(world, member):
    res = await post(world, INTAKE, intake(judged(**{member: "x"})))
    assert res.status_code == 400 and refusal(res)["error"] == "invalid_body"
    assert [f["loc"] for f in refusal(res)["fields"]] == [f"pairs.0.{member}"]
    assert "x" not in json.dumps(refusal(res)["fields"]).replace("extra_forbidden", ""), "no value echoed"
    assert await _rows() == 0


@pytest.mark.parametrize("where", ["top", "anchor", "models", "prompt_versions"])
async def test_an_unknown_member_anywhere_is_400(world, where):
    body = intake()
    if where == "top":
        body["title"] = "x"
    elif where == "anchor":
        body["anchor"]["title"] = "x"
    else:
        body["pairs"][0][where]["title"] = "x"
    res = await post(world, INTAKE, body)
    assert res.status_code == 400 and await _rows() == 0


@pytest.mark.parametrize("pair_over", [
    {"verdict": "same"}, {"verdict": "Confirmed"}, {"grain": "listing"}, {"grain": None},
    {"fields": ["brand", "brand"]}, {"fields": ["colour"]}, {"fields": "brand"},
    {"store_product_id": "abc"}, {"store_product_id": "gid://shopify/ProductVariant/1"},
    {"store_variant_id": "gid://shopify/Product/1"}, {"store_variant_id": ""},
    {"input_fingerprint": "A" * 64}, {"input_fingerprint": "a" * 63},
    {"models": {"matcher": "model-m-1"}}, {"models": {"matcher": "Model M", "sceptic": "model-s-1"}},
    {"prompt_versions": {"matcher": "p2"}}, {"judge_version": ""}, {"judge_version": "lj v2"},
    {"source": "store_page"}, {"seller_domain": 7}, {"store_product_id": 1001},
    {"found_by": None}, {"found_by": "crawl"}, {"not_shown_reason": "veto"}, {"not_shown_reason": None, "verdict": "likely", "grain": "family", "found_by": "seed"},
    {"verdict": "not_shown", "grain": None}, {"verdict": "not_shown", "not_shown_reason": "deadline"},
    {"verdict": "not_shown", "not_shown_reason": None},
])
async def test_a_malformed_pair_is_400_for_the_whole_body(world, pair_over):
    res = await post(world, INTAKE, intake(judged(seller_domain="seller-b.invalid"), judged(**pair_over)))
    assert res.status_code == 400 and refusal(res)["error"] == "invalid_body", res.text
    assert await _rows() == 0


async def test_a_pair_without_found_by_is_400(world):
    body = intake()
    del body["pairs"][0]["found_by"]
    res = await post(world, INTAKE, body)
    assert res.status_code == 400 and await _rows() == 0


@pytest.mark.parametrize("key", ["prod::merchant-a::shopify::1001", "prod::agent_seed::retailer::seller-a.invalid",
                                 "ext:serum-30ml::ab12cd34", "ext:test:serum-30ml", "sig_" + "0" * 32])
async def test_the_product_key_shapes_we_mint_are_anchors(world, key):
    res = await post(world, INTAKE, intake(anchor={"product_key": key}))
    assert res.json()["counts"] == {"inserted": 1}, key


@pytest.mark.parametrize("anchor", [{}, {"product_key": ANCHOR_KEY, "partner_anchor_fingerprint": PARTNER_FP},
                                    {"product_key": "has space"}, {"partner_anchor_fingerprint": "zz"},
                                    {"product_key": ""}, {"product_key": "https://seller-a.invalid/p/1"},
                                    {"product_key": "prod::m::shopify::a/b"}, {"product_key": "ext:a b::1"},
                                    {"product_key": "ext:a\tb"}, {"product_key": "prod::m::x://y"},
                                    {"product_key": "sig_xyz"}, {"product_key": "sig_" + "A" * 32},
                                    {"product_key": "ck_" + "0" * 32}, {"product_key": "serum-30ml"},
                                    {"product_key": "prod::"}, {"product_key": "ext:"}])
async def test_the_anchor_is_exactly_one_well_formed_key(world, anchor):
    res = await post(world, INTAKE, intake(anchor=anchor))
    assert res.status_code == 400
    res = await post(world, POINTERS, pointers_body(anchor=anchor))
    assert res.status_code == 400


@pytest.mark.parametrize("over", [{"market": "us"}, {"market": "USA"}, {"market": None}, {"request_id": ""},
                                  {"request_id": "has space"}, {"pairs": []}])
async def test_the_envelope_is_validated(world, over):
    res = await post(world, INTAKE, intake(**over))
    assert res.status_code == 400 and await _rows() == 0


async def test_more_than_eight_pairs_is_400_and_eight_are_kept(world):
    nine = [judged(seller_domain=f"seller-{i}.invalid") for i in range(9)]
    res = await post(world, INTAKE, intake(*nine))
    assert res.status_code == 400 and await _rows() == 0
    res = await post(world, INTAKE, intake(*nine[:8]))
    assert res.json()["counts"] == {"inserted": 8}


async def test_a_body_over_the_cap_is_413_before_it_is_parsed(world):
    big = json.dumps(intake()).encode() + b" " * route.MAX_REQUEST_BYTES
    res = await post(world, INTAKE, None, raw=big)
    assert (res.status_code, refusal(res)) == (413, {"error": "payload_too_large"})

    async def chunks():
        yield json.dumps(intake()).encode()
        yield b" " * route.MAX_REQUEST_BYTES

    res = await world.post(INTAKE, content=chunks(), headers={"X-API-Key": GATEWAY_KEY,
                                                              "Content-Type": "application/json"})
    assert res.status_code == 413 and await _rows() == 0


async def test_not_json_is_400(world):
    res = await post(world, INTAKE, None, raw=b"{not json")
    assert (res.status_code, refusal(res)) == (400, {"error": "invalid_body", "fields": []})


def test_the_body_schema_has_no_member_for_listing_content():
    members = set()
    for model in (route.IntakeBody, route.JudgedPair, route.Anchor, route.Roles, route.PromptVersions,
                  route.PointersBody):
        members |= set(model.model_fields)
    assert members == {"request_id", "market", "anchor", "pairs", "source", "seller_domain", "store_product_id",
                       "store_variant_id", "verdict", "grain", "fields", "judge_version", "models",
                       "prompt_versions", "input_fingerprint", "product_key", "partner_anchor_fingerprint",
                       "matcher", "sceptic", "found_by", "not_shown_reason", "candidates"}
    assert set(route.Candidate.model_fields) == {"seller_domain", "store_product_id", "store_variant_id"}


# ── the pointers ─────────────────────────────────────────────────────────────────────────────


async def test_on_the_pointers_are_the_active_ones_newest_first_capped_at_eight_with_no_price(world):
    for i in range(10):
        await post(world, INTAKE, intake(judged(seller_domain=f"seller-{i}.invalid")))
        await database.execute(
            f"UPDATE {store.TABLE} SET last_judged_at = datetime('now', '-' || :m || ' minutes') WHERE seller_domain = :d",
            {"m": 100 - i, "d": f"seller-{i}.invalid"})
    await post(world, INTAKE, intake(not_shown("disagreed", seller_domain="seller-9.invalid", input_fingerprint=FP_B)))
    await post(world, INTAKE, intake(judged(seller_domain="seller-x.invalid"), market="CA"))
    res = await post(world, POINTERS, pointers_body(candidates=[cand("seller-9.invalid"), cand("seller-5.invalid")]))
    assert res.status_code == 200
    body = res.json()
    assert set(body) == {"mode", "pointers", "blocked"} and body["mode"] == "on"
    assert body["blocked"] == [{"seller_domain": "seller-9.invalid", "store_product_id": "1001", "store_variant_id": "2001"}]
    assert [p["seller_domain"] for p in body["pointers"]] == [f"seller-{i}.invalid" for i in range(8, 0, -1)]
    for p in body["pointers"]:
        assert set(p) == {"seller_domain", "store_product_id", "store_variant_id", "verdict", "grain",
                          "input_fingerprint", "judged_at"}
        assert p["input_fingerprint"] == FP_A
    other = await post(world, POINTERS, pointers_body(anchor={"partner_anchor_fingerprint": PARTNER_FP}))
    assert other.json()["pointers"] == []


async def test_shadow_reads_and_answers_no_pointers_and_no_blocked_pairs(world, monkeypatch):
    await post(world, INTAKE, intake())
    await post(world, INTAKE, intake(not_shown("veto", seller_domain="seller-b.invalid")))
    monkeypatch.setenv(FLAG, "shadow")
    res = await post(world, POINTERS, pointers_body(candidates=[cand("seller-b.invalid")]))
    assert res.json() == {"mode": "shadow", "pointers": [], "blocked": [], "would_return": 1, "would_block": 1}


async def test_blocked_is_exactly_the_reverted_candidates_however_many_rows_exist(world):
    for i in range(12):
        await post(world, INTAKE, intake(not_shown("veto", seller_domain=f"seller-{i}.invalid")))
    asked = [cand(f"seller-{i}.invalid") for i in (0, 3, 11, 7, 1, 9, 2, 4)]
    res = await post(world, POINTERS, pointers_body(candidates=asked))
    assert res.json()["blocked"] == asked
    gids = [cand("seller-0.invalid", "gid://shopify/Product/1001", "gid://shopify/ProductVariant/2001")]
    res = await post(world, POINTERS, pointers_body(candidates=gids))
    assert res.json()["blocked"] == [cand("seller-0.invalid")], "a gid candidate is matched as its bare id"
    res = await post(world, POINTERS, pointers_body(candidates=[]))
    assert res.json()["blocked"] == []


@pytest.mark.parametrize("candidates", [
    [cand(f"seller-{i}.invalid") for i in range(9)],
    [cand("shop.seller-a.invalid")], [cand("www.seller-a.invalid")], [cand("Seller-A.invalid")],
    [cand(product="01001")], [cand(variant="0")], [cand(product="abc")],
    [{**cand(), "title": "x"}], [{"seller_domain": "seller-a.invalid", "store_product_id": "1001"}],
])
async def test_a_non_canonical_or_oversized_candidate_list_is_400_so_the_gateway_fails_closed(world, candidates):
    res = await post(world, POINTERS, pointers_body(candidates=candidates))
    assert res.status_code == 400


async def test_the_candidates_member_is_required(world):
    body = pointers_body()
    del body["candidates"]
    assert (await post(world, POINTERS, body)).status_code == 400


@pytest.mark.parametrize("over", [{"limit": 50}, {"title": "x"}, {"market": "us"}, {"request_id": REQUEST_ID}])
async def test_the_pointer_body_is_strict(world, over):
    res = await post(world, POINTERS, pointers_body(**over))
    assert res.status_code == 400


# ── the log line ─────────────────────────────────────────────────────────────────────────────


async def test_one_line_per_call_with_counts_only(world, lines):
    await post(world, INTAKE, intake(judged(), judged(source="shopify_global_catalog", seller_domain="seller-c.invalid"),
                                     anchor={"product_key": ANCHOR_KEY}))
    await post(world, POINTERS, pointers_body())
    mine = [l for l in lines if l.startswith("identity_lane_")]
    assert len(mine) == 2, mine
    assert mine[0].startswith("identity_lane_intake mode=on pairs=2 kept=1 ")
    assert "catalog_not_kept=1" in mine[0] and "inserted=1" in mine[0]
    assert mine[1] == "identity_lane_pointers mode=on read=true pointers=1 blocked=0"
    for line in lines:
        for secret in ("seller-a", "seller-c", ".invalid", "1001", "2001", ANCHOR_KEY, REQUEST_ID, FP_A, "model-m-1"):
            assert secret not in line, (secret, line)
