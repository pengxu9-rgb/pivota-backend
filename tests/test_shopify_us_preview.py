"""Offline, authenticated selected-link trial. Only synthetic buyers and the local SQLite fixture."""
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services import agent_rollout, mcp_oauth_as
from services.payment_orchestration import cart_check, promotion_preview, shopify_us_preview as trial
from services.reap_agentic_purchase import PurchaseRefused
from tests.test_shopify_selected_us_url import (  # noqa: F401 - SQLite and no-network fixtures
    IS_POSTGRES, LOCAL, VID, LINK_PREPARE, _db, _env, _no_network, _market_response,
    client, connected, database, door_mounted, dynamic_shop, error, link_pilot, live, prepare_auth_agent,
    prepare_auth_app, prepare_seed_cleanup, preview, public_shop, unchanged_state,
)
from shopify_live_link_cases import DOMAIN, DOOR, URL, _buckets, _live_create, forget_first_sights, verdict_rows


pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="SQLite route fixture")
ISSUER = "https://fixture.example"
CLIENT = "shared-fixture-client"
SUBJECT = "fixture-buyer-a"
NOW = 1_900_000_000


def _row(agent, *, issuer=ISSUER, client=CLIENT, subject=SUBJECT, purpose=trial.PURPOSE):
    return [agent_rollout.fingerprint(purpose, agent, issuer, client, subject), NOW, NOW + 7 * 86400, True]


def _scope(agent, start=NOW, end=NOW + 7 * 86400, **identity):
    search = _row(agent, purpose="search-v1", **identity)[0]
    data = f'["shopify-hosted-scope-v1","{search}",{start},{end}]'
    return [hashlib.sha256(data.encode()).hexdigest(), start, end, True]


@pytest.fixture
def enrolled(monkeypatch, prepare_auth_agent):
    monkeypatch.setenv("MCP_PURCHASE_CLIENT_ID", CLIENT)
    monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", prepare_auth_agent)
    monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "1")
    monkeypatch.delenv(agent_rollout.ROLLOUT, raising=False)
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.SELECTED_US_URL, "preview")
    monkeypatch.setenv(trial.GRANT, json.dumps([_row(prepare_auth_agent)]))
    monkeypatch.setenv(trial.SCOPE, json.dumps([_scope(prepare_auth_agent)]))
    monkeypatch.setattr(trial, "time", SimpleNamespace(time=lambda: NOW))
    return prepare_auth_agent


@pytest.fixture
async def hosted(dynamic_shop, prepare_auth_app, monkeypatch, enrolled):
    d = dynamic_shop
    monkeypatch.setattr(d.routes, "hosted_terms", lambda: "fixture-terms")
    d.buyer = d.routes.OAuthBuyer(agent_user_ref="fixture-owner", issuer=ISSUER, subject=SUBJECT,
                                  client_id=CLIENT, checkout_scope=True, pilot=True)
    monkeypatch.setitem(prepare_auth_app.dependency_overrides, d.routes.purchase_buyer, lambda: d.buyer)
    _market_response(d.shop, url=LOCAL)
    return d


@pytest.fixture
async def shop(hosted):
    await database.execute("ALTER TABLE a2a_shopify_link_evidence ADD COLUMN us_url_proof TEXT")
    return hosted


async def _read(client, shop):
    headers = {**shop.headers, cart_check.HEADER: cart_check.VERSION}
    return await client.post(LINK_PREPARE, headers=headers, json=dict(preview(), quantity=1))


def _refused(result):
    assert result.status_code == 409 and error(result) == "row_variant_unverified", result.text


def test_only_one_well_formed_current_purpose_bound_grant(enrolled, monkeypatch):
    row = _row(enrolled)
    key, issued, expiry, _ = row
    valid = trial.bind(enrolled, ISSUER, CLIENT, SUBJECT)
    assert valid and valid.active()
    for invalid in (
        [], row, [row, row], [row, _row(enrolled, subject="fixture-buyer-b")], [row + ["extra"]],
        [row[:-1]], [None], {}, [dict(digest=key, issued=issued, expires=expiry, allowed=True)],
        [[key, issued, expiry, 1]], [[key, issued, expiry, False]], [[key, issued, float(expiry), True]],
        [[key, float(issued), expiry, True]], [[key, issued + 1, expiry, True]],
        [[key, issued - 1, issued, True]], [[key, issued, expiry + 1, True]],
        [_row("different-agent")], [_row(enrolled, purpose="buyer-v1")],
        [_row(enrolled, issuer="https://other.example")], [_row(enrolled, client="other-client")],
        [_row(enrolled, subject="fixture-buyer-b")],
    ):
        monkeypatch.setenv(trial.GRANT, json.dumps(invalid))
        assert trial.bind(enrolled, ISSUER, CLIENT, SUBJECT) is None
        assert not valid.active()
    for raw in ("", "{", " " * 513 + json.dumps([row])):
        monkeypatch.setenv(trial.GRANT, raw)
        assert trial.bind(enrolled, ISSUER, CLIENT, SUBJECT) is None
    guest = mcp_oauth_as.GUEST_SUBJECT_PREFIX + "fixture"
    monkeypatch.setenv(trial.GRANT, json.dumps([_row(enrolled, subject=guest)]))
    assert trial.bind(enrolled, ISSUER, CLIENT, guest) is None


async def test_only_named_buyer_on_the_shared_client_gets_a_nonbinding_preview(client, shop, monkeypatch):
    monkeypatch.setattr(promotion_preview, "active", lambda: True)
    monkeypatch.setattr(promotion_preview, "enrich", AsyncMock(return_value={}))
    monkeypatch.setenv(cart_check.FLAG, "1")
    monkeypatch.setattr(cart_check, "check", AsyncMock(return_value={}))
    before = await unchanged_state()
    verdicts = await verdict_rows()
    result = await _read(client, shop)
    assert result.status_code == 200, result.text
    answer = result.json()
    assert answer["consent_required"] is True and answer["consent_mode"] == "hosted"
    assert answer["consent_version"] == "fixture-terms" and "cart_check" not in answer
    selection = answer["selection"]
    assert (selection["variant_id"], selection["quantity"], selection["unit_price_minor"],
            selection["currency"]) == (VID, 1, 1450, "USD")
    assert SUBJECT not in result.text and _row(shop.caller.agent_id)[0] not in result.text
    assert _scope(shop.caller.agent_id)[0] not in result.text
    assert result.headers["cache-control"] == "no-store"
    assert len(shop.calls) == 1
    promotion_preview.enrich.assert_not_awaited()
    cart_check.check.assert_not_awaited()
    assert await verdict_rows() == verdicts == []
    buckets = await _buckets()
    assert buckets["store_check:first:" + DOMAIN] == 1 and buckets["store_check:host:" + DOMAIN] == 1
    shop.buyer = shop.buyer.model_copy(update={"subject": "fixture-buyer-b", "agent_user_ref": "another-owner"})
    limited = await _read(client, shop)
    assert limited.status_code == 429 and len(shop.calls) == 1
    await forget_first_sights()  # Simulate expiry of the ordinary first-sight cooldown.
    _refused(await _read(client, shop))
    assert await verdict_rows() == verdicts
    await forget_first_sights()
    _market_response(shop.shop)
    assert (await _read(client, shop)).status_code == 200  # The ordinary literal link is unaffected.
    assert await verdict_rows() == [(DOMAIN, "US", "positive", "first_sight", "first_sight_passed")]
    assert await unchanged_state() == before
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_shopify_link_evidence") == 0


@pytest.mark.parametrize("changed", [
    {"issuer": "https://other.example"}, {"client_id": "other-client"},
    {"pilot": False}, {"checkout_scope": False}, {"partner": True}, {"remapped": True},
])
async def test_no_trial_for_wrong_issuer_client_partner_or_unenrolled_buyer(client, shop, monkeypatch, changed):
    if "partner" in changed:
        shop.buyer = shop.routes.AgentUserContext(agent_user_ref="fixture-owner", issuer=ISSUER, subject=SUBJECT)
    elif "remapped" in changed:
        monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", "other-agent")
    else:
        shop.buyer = shop.buyer.model_copy(update=changed)
    if "pilot" in changed or "checkout_scope" in changed:
        assert (await _read(client, shop)).status_code == 404
    else:
        _refused(await _read(client, shop))


async def test_migration_345_is_required_even_for_preview(client, hosted):
    _market_response(hosted.shop)
    assert (await _read(client, hosted)).status_code == 200
    _market_response(hosted.shop, url=LOCAL)
    _refused(await _read(client, hosted))


@pytest.mark.parametrize("failure", ["seller", "stock", "price", "variant"])
async def test_trial_preserves_seller_stock_price_and_variant_guards(client, shop, monkeypatch, failure):
    node = shop.shop.response["data"]["node"]
    if failure == "seller":
        monkeypatch.setattr(live, "_index_exclusion", AsyncMock(side_effect=PurchaseRefused("seller_excluded")))
    elif failure == "stock":
        node["currentlyNotInStock"] = True
    elif failure == "price":
        node["price"]["amount"] = "0"
    else:
        node["id"] = "gid://shopify/ProductVariant/123"
    result = await _read(client, shop)
    assert result.status_code == 409, result.text
    if failure == "seller":
        assert error(result) == "seller_excluded"


async def test_preview_permission_cannot_be_supplied_by_request(client, shop):
    shop.buyer = shop.buyer.model_copy(update={"subject": "fixture-buyer-b"})
    body = dict(preview(), quantity=1, us_preview=_row(shop.caller.agent_id))
    result = await client.post(LINK_PREPARE, headers=shop.headers, json=body)
    assert error(result) == "invalid_request" and not shop.calls


@pytest.mark.parametrize("mode,raw", [
    (None, "valid"), ("0", "valid"), ("1", "valid"), ("true", "valid"), ("PREVIEW", "valid"),
    ("1", ""), ("1", "{"), ("1", "[]"), ("preview", ""), ("preview", "{"), ("preview", None),
])
async def test_missing_disabled_or_conflicting_settings_fail_closed(client, shop, monkeypatch, mode, raw):
    if mode is None:
        monkeypatch.delenv(live.SELECTED_US_URL)
    else:
        monkeypatch.setenv(live.SELECTED_US_URL, mode)
    if raw is None:
        monkeypatch.delenv(trial.GRANT)
    elif raw != "valid":
        monkeypatch.setenv(trial.GRANT, raw)
    _refused(await _read(client, shop))


@pytest.mark.parametrize("change", ["withdraw", "replace", "expire", "disable", "oauth_off", "mapping",
                                    "pilot", "terms", "scope_withdraw", "scope_replace"])
async def test_recheck_after_the_last_await_before_reply(client, shop, monkeypatch, change):
    clear = shop.routes.agenpaz.clear
    if change == "scope_replace":
        # Both scopes contain this shorter grant. The replacement alone must revoke the in-flight read.
        row = _row(shop.caller.agent_id)
        row[2] = NOW + 300
        monkeypatch.setenv(trial.GRANT, json.dumps([row]))

    async def revoke(*args, **kwargs):
        if change == "withdraw":
            monkeypatch.delenv(trial.GRANT)
        elif change == "scope_withdraw":
            monkeypatch.delenv(trial.SCOPE)
        elif change == "scope_replace":
            monkeypatch.setenv(trial.SCOPE, json.dumps([_scope(shop.caller.agent_id, end=NOW + 3600)]))
        elif change == "replace":
            row = _row(shop.caller.agent_id)
            row[2] -= 1
            monkeypatch.setenv(trial.GRANT, json.dumps([row]))
        elif change == "expire":
            monkeypatch.setattr(trial.time, "time", lambda: NOW + 7 * 86400)
        elif change == "disable":
            monkeypatch.setenv(live.SELECTED_US_URL, "0")
        elif change == "oauth_off":
            monkeypatch.setenv("MCP_PURCHASE_OAUTH_ENABLED", "0")
        elif change == "pilot":
            monkeypatch.setenv(agent_rollout.ROLLOUT, "[]")
        elif change == "terms":
            monkeypatch.setattr(shop.routes, "hosted_terms", lambda: None)
        else:
            monkeypatch.setenv("MCP_PURCHASE_AGENT_ID", "another-agent")

    changed = AsyncMock(side_effect=revoke)

    async def clear_then_revoke(*args, **kwargs):
        allowed = await clear(*args, **kwargs)
        if allowed and shop.calls:
            await changed()
        return allowed

    monkeypatch.setattr(shop.routes.agenpaz, "clear", clear_then_revoke)
    _refused(await _read(client, shop))
    changed.assert_awaited_once()
    assert await verdict_rows() == []


async def test_successful_preview_never_authorizes_creation(client, shop):
    before = await unchanged_state()
    result = await _read(client, shop)
    assert result.status_code == 200, result.text
    body = _live_create(result.json()["selection"], URL, "trial-does-not-authorize-creation")
    body["buyer"]["consent_version"] = result.json()["consent_version"]
    await forget_first_sights()
    opened = await client.post(DOOR, headers=shop.headers, json=body)
    _refused(opened)
    assert len(shop.calls) == 2
    assert await unchanged_state() == before
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_shopify_link_evidence") == 0


async def test_trial_proof_cannot_be_saved_or_used_to_verify_an_existing_order(shop, monkeypatch):
    grant = trial.bind(shop.caller.agent_id, ISSUER, CLIENT, SUBJECT)
    assert grant and grant.active()
    store = live.PublicHost(DOMAIN, True)
    selection = await live.select_unseen(store=store, url=URL, variant=VID, quantity=1, require_seller=lambda _: None,
                                         market="US", allow_us_url=True, us_preview=grant)
    assert selection.localized_us and selection.preview_only
    for mode in ("preview", "1"):
        with monkeypatch.context() as patch:
            if mode == "1":
                patch.delenv(trial.GRANT)
                patch.delenv(trial.SCOPE)
                patch.setenv(live.SELECTED_US_URL, mode)
                assert live._us_url_enabled() and not live._us_url_enabled(grant)
            with pytest.raises(PurchaseRefused) as saved:
                await live.save("fixture-purchase", selection, "fixture-click")
            assert saved.value.reason == "row_variant_unverified"
    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_shopify_link_evidence") == 0
    with pytest.raises(PurchaseRefused) as worker:
        await live._public_proof(store, "new-shade", VID, 1, market="US", existing=True,
                                 allow_us_url=True, us_preview=grant)
    assert worker.value.verification_reason == "variant_mismatch"


@pytest.mark.parametrize("overrun", [0, 1, 86400])
async def test_original_screening_deadline_is_a_hard_cutoff(client, shop, monkeypatch, overrun):
    original_end = NOW + 3600
    monkeypatch.setenv(trial.SCOPE, json.dumps([_scope(shop.caller.agent_id, end=original_end)]))
    row = _row(shop.caller.agent_id)
    row[2] = original_end + overrun
    monkeypatch.setenv(trial.GRANT, json.dumps([row]))
    monkeypatch.setattr(trial.time, "time", lambda: original_end)
    _refused(await _read(client, shop))


def test_scope_requires_one_approved_original_enrollment(enrolled, monkeypatch):
    scope = _scope(enrolled)
    key, start, end, _ = scope
    short = _row(enrolled)
    short[2] = NOW + 300
    monkeypatch.setenv(trial.GRANT, json.dumps([short]))
    valid = trial.bind(enrolled, ISSUER, CLIENT, SUBJECT)
    assert valid and valid.active()
    for raw in (
        None, "", "{", " " * 513 + json.dumps([scope]), "[]", json.dumps(scope),
        json.dumps([scope, scope]), json.dumps([scope + [True]]),
        json.dumps([_scope(enrolled, end=end + 1)]),  # Over seven days, even with a valid digest.
        json.dumps([_scope(enrolled, start=NOW + 1)]), json.dumps([_scope(enrolled, start=NOW - 1, end=NOW)]),
        json.dumps([[key, start, end, False]]), json.dumps([[key, start, end, 1]]),
        json.dumps([[key, str(start), end, True]]), json.dumps([[key, start, float(end), True]]),
        json.dumps([[key, start, end - 1, True]]),  # Changed time, same digest.
        json.dumps([_row(enrolled)]), json.dumps([_row(enrolled, purpose="search-v1")]),
        json.dumps([_scope("another-agent")]), json.dumps([_scope(enrolled, issuer="https://other.example")]),
        json.dumps([_scope(enrolled, client="different")]), json.dumps([_scope(enrolled, subject="other")]),
    ):
        if raw is None:
            monkeypatch.delenv(trial.SCOPE)
        else:
            monkeypatch.setenv(trial.SCOPE, raw)
        assert trial.bind(enrolled, ISSUER, CLIENT, SUBJECT) is None
        assert not valid.active()


def test_grant_must_fit_completely_even_while_both_windows_are_active(enrolled, monkeypatch):
    monkeypatch.setenv(trial.SCOPE, json.dumps([_scope(enrolled, end=NOW + 3600)]))
    key = _row(enrolled)[0]
    for start, end, allowed in (
        (NOW - 1, NOW + 3600, False), (NOW, NOW + 3601, False), (NOW, NOW + 3600, True),
        (NOW, NOW + 120, True),
    ):
        monkeypatch.setenv(trial.GRANT, json.dumps([[key, start, end, True]]))
        grant = trial.bind(enrolled, ISSUER, CLIENT, SUBJECT)
        assert bool(grant and grant.active()) == allowed


async def test_replacement_buyer_with_fresh_grant_cannot_inherit_private_scope(client, shop, monkeypatch):
    shop.buyer = shop.buyer.model_copy(update={"subject": "fixture-buyer-b", "agent_user_ref": "another-owner"})
    other = _row(shop.caller.agent_id, subject=shop.buyer.subject)
    monkeypatch.setenv(trial.GRANT, json.dumps([other]))
    _refused(await _read(client, shop))
    assert await verdict_rows() == []


def test_scope_alone_cannot_enable_broad_mode(enrolled, monkeypatch):
    monkeypatch.delenv(trial.GRANT)
    monkeypatch.setenv(live.SELECTED_US_URL, "1")
    assert not live._us_url_enabled()
    monkeypatch.setenv(trial.SCOPE, "")
    assert not live._us_url_enabled()
    monkeypatch.delenv(trial.SCOPE)
    assert live._us_url_enabled()


@pytest.mark.parametrize("url,approved,market,quantity,expect_cart", [
    (LOCAL, True, "US", 1, False),
    (URL, True, "US", 1, False),
    (URL, False, "US", 1, True),
    (URL, True, "US", 2, False),
    (URL, True, "CA", 1, True),
])
async def test_one_account_trial_never_opens_an_advisory_cart(
        client, shop, monkeypatch, url, approved, market, quantity, expect_cart):
    # A previously localized seller can start returning its literal US URL.
    # That change must not send this buyer to the anonymous cart transport.
    from services.payment_orchestration import shopify_cart
    monkeypatch.setenv(promotion_preview.FLAG, "1")
    monkeypatch.setenv(cart_check.FLAG, "1")
    monkeypatch.setattr(promotion_preview, "enrich", AsyncMock(return_value={}))
    cart = AsyncMock(return_value=shopify_cart.Cart("https://store.example/cart/example", 1450, 0, 1450, False))
    monkeypatch.setattr(cart_check, "_cart", cart)
    monkeypatch.setenv(live.a2a_markets.MARKETS_ENV, "US,CA")
    _market_response(shop.shop, url=url, country=market, currency="CAD" if market == "CA" else "USD")
    if not approved:
        shop.buyer = shop.buyer.model_copy(update={"subject": "fixture-buyer-b", "agent_user_ref": "another-owner"})
    headers = {**shop.headers, cart_check.HEADER: cart_check.VERSION}
    item = dict(preview(), quantity=quantity, market_country=market)
    response = await client.post(LINK_PREPARE, headers=headers, json=item)
    if quantity != 1:
        _refused(response)
        cart.assert_not_awaited()
        return
    assert response.status_code == 200, response.text
    assert response.json()["selection"]["variant_id"] == VID
    assert response.json()["consent_required"] is True
    if not expect_cart:
        cart.assert_not_awaited()
        assert "cart_check" not in response.json()
    else:
        cart.assert_awaited_once()
        assert response.json()["cart_check"]["status"] == "checked"
