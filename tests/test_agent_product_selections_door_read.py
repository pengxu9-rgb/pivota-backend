"""routes/agent_product_selections.py: the picker's live door read (Peng 12-16).

The page's server reads the store's UCP door just before eligibility, quote and approve and sends what the store said
(`door_read`, or `door_reads` per variant). Here: it is passed on ONLY while A2A_DOOR_LIVE_PROOF_ENABLED is on, the
internal selection key admits it (no gateway identity is asked for), and a malformed field is refused before any
read. What the read PROVES is the loader's rule, run for real in tests/a2a_door_live_proof_cases.py (`test_selection_*`)
and, for the create the approve opens, in that file's create cases.
"""

from __future__ import annotations

import pytest
from fastapi.responses import JSONResponse

import routes.agent_commerce_purchases as door
import routes.agent_commerce_reap as reap_routes
import services.a2a_door_live_proof as door_live
import services.reap_agentic_purchase as reap_svc
from services.payment_orchestration import router as rail_router
from tests.test_agent_commerce_purchase_create import (  # noqa: F401 - autouse fixtures and the link-lane stubs
    AGENT, FACTS, SHOP, VARIANT, _db, _env, _no_network, stubs,
)
from tests.test_agent_product_selections_approve import approval, call, opened, page, quoted  # noqa: F401
from tests.test_agent_product_selections_db import isolated_db  # noqa: F401

REAL_PREPARE = door._prepare_link_selection  # before the `page` fixture stubs it
FLAG = door_live.A2A_DOOR_LIVE_PROOF_ENABLED_ENV
READ = {"source": "ucp_lookup_catalog", "host": SHOP, "market": "US", "variant_id": VARIANT, "outcome": "found",
        "product_handle": "gloss", "available": True, "price_minor": 2820, "currency": "USD",
        "read_at": "2026-12-16T00:00:00Z"}


def capture_prepare(monkeypatch, page):
    """The quote's preview, recording the `door_read` it was handed (absent: the key was not passed at all)."""
    seen = []

    async def prepare(context, req, **kwargs):
        seen.append(kwargs)
        return JSONResponse(content={"execution_rail": "a2a", "selection": {
            "variant_id": req.variant_id, "unit_price_minor": page.stubs.facts["our_price_minor"], "currency": "USD",
            "product_name": FACTS["product_name"], "variant_title": FACTS["variant_title"]}})

    monkeypatch.setattr(door, "_prepare_link_selection", prepare)
    return seen


# ── quote ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def test_quote_passes_the_read_on_only_while_the_door_proof_is_on(page, monkeypatch):
    seen = capture_prepare(monkeypatch, page)
    row = await opened(page)
    monkeypatch.setenv(FLAG, "0")
    off = await call(f"/{row['selection_id']}/quote", {"version": 1, "variant_id": VARIANT, "door_read": READ})
    assert off.status_code == 200, off.text
    monkeypatch.setenv(FLAG, "1")
    on = await call(f"/{row['selection_id']}/quote", {"version": off.json()["version"], "variant_id": VARIANT,
                                                     "door_read": READ})
    assert on.status_code == 200, on.text
    plain = await call(f"/{row['selection_id']}/quote", {"version": on.json()["version"], "variant_id": VARIANT})
    assert plain.status_code == 200, plain.text
    assert seen == [{}, {"door_read": READ}, {}]


@pytest.mark.parametrize("bad", [[], "found", 1, None])
async def test_quote_refuses_a_door_read_that_is_not_an_object(page, monkeypatch, bad):
    monkeypatch.setenv(FLAG, "1")
    seen = capture_prepare(monkeypatch, page)
    row = await opened(page)
    response = await call(f"/{row['selection_id']}/quote", {"version": 1, "variant_id": VARIANT, "door_read": bad})
    assert response.json() == {"error": "invalid_selection_state"} and seen == []


async def test_quote_still_refuses_any_other_extra_field(page, monkeypatch):
    seen = capture_prepare(monkeypatch, page)
    row = await opened(page)
    response = await call(f"/{row['selection_id']}/quote", {"version": 1, "variant_id": VARIANT, "door_reads": {}})
    assert response.json() == {"error": "invalid_selection_state"} and seen == []


async def test_quote_answers_the_stores_quoted_price_the_create_will_charge(page, monkeypatch):
    """The REAL preview: a load that took the store's price as a live quote answers THAT price, the create's money."""
    from datetime import datetime, timezone

    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setattr(door, "_prepare_link_selection", REAL_PREPARE)
    handed = []

    async def nothing(*args, **kwargs):
        return None

    async def resolve(context, host, normalized, market):
        return FACTS["product_key"]

    async def checked(*, door_read=None, variant_id, **kwargs):
        handed.append(door_read)
        quote = door_live.DoorLiveProof(variant_id, 2500, "USD", datetime.now(timezone.utc))
        return {**FACTS, "our_price_minor": 2820, "currency": "USD", "door_quote": quote}, variant_id, "sku"

    async def alive(**kwargs):
        return True

    async def may_run(*args, **kwargs):
        return True

    monkeypatch.setattr(door, "_eligible_link_store", nothing)
    monkeypatch.setattr(door, "_unseen_link", nothing)
    monkeypatch.setattr(door, "_a2a_worker_alive", alive)
    monkeypatch.setattr(door, "_a2a_agent_may_run", may_run)
    monkeypatch.setattr(door, "_link_rail", lambda: "a2a")
    monkeypatch.setattr(rail_router, "choose_rail", lambda **kwargs: rail_router.RailChoice(
        rail="a2a", basis="orchestrator_selected_rail"))
    monkeypatch.setattr(reap_routes, "_resolve_link_for_agent", resolve)
    monkeypatch.setattr(reap_routes, "_refuse_if_seller_excluded", nothing)
    monkeypatch.setattr(reap_routes, "_checked_cart_selection", checked)
    row = await opened(page)
    response = await call(f"/{row['selection_id']}/quote", {"version": 1, "variant_id": VARIANT, "door_read": READ})
    assert response.status_code == 200, response.text
    assert response.json()["quote"]["unit_minor"] == 2500 and handed == [READ]

    async def other_variant(*, door_read=None, variant_id, **kwargs):
        quote = door_live.DoorLiveProof("1234567", 2500, "USD", datetime.now(timezone.utc))
        return {**FACTS, "our_price_minor": 2820, "currency": "USD", "door_quote": quote}, variant_id, "sku"

    monkeypatch.setattr(reap_routes, "_checked_cart_selection", other_variant)
    again = await call(f"/{row['selection_id']}/quote", {"version": response.json()["version"], "variant_id": VARIANT,
                                                         "door_read": READ})
    assert again.json() == {"error": "row_variant_unverified"}


# ── eligibility ────────────────────────────────────────────────────────────────────────────────────────────────


def stub_eligibility(monkeypatch):
    handed = {}

    async def nothing(*args, **kwargs):
        return None

    async def resolve(context, host, normalized, market):
        return "pk_1"

    async def checked(*, variant_id, door_read=None, **kwargs):
        handed[variant_id] = door_read
        if door_read is None:
            raise reap_svc.PurchaseRefused("row_variant_unverified")
        return dict(FACTS), variant_id, "sku"

    monkeypatch.setattr(door, "_eligible_link_store", nothing)
    monkeypatch.setattr(reap_routes, "_resolve_link_for_agent", resolve)
    monkeypatch.setattr(reap_routes, "_refuse_if_seller_excluded", nothing)
    monkeypatch.setattr(reap_routes, "_checked_cart_selection", checked)
    return handed


async def test_eligibility_hands_each_variant_its_own_read_while_on(page, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    handed = stub_eligibility(monkeypatch)
    row = await opened(page)
    response = await call(f"/{row['selection_id']}/eligibility", {"variant_ids": [VARIANT, "2"],
                                                                  "door_reads": {VARIANT: READ}})
    assert response.json() == {"selection_id": row["selection_id"], "eligible": [VARIANT],
                               "refused": {"2": "row_variant_unverified"}}
    assert handed == {VARIANT: READ, "2": None}


async def test_eligibility_ignores_the_reads_while_off(page, monkeypatch):
    monkeypatch.setenv(FLAG, "0")
    handed = stub_eligibility(monkeypatch)
    row = await opened(page)
    response = await call(f"/{row['selection_id']}/eligibility", {"variant_ids": [VARIANT], "door_reads": {VARIANT: READ}})
    assert response.json()["eligible"] == [] and handed == {VARIANT: None}


async def test_eligibility_takes_a_read_for_every_one_of_a_hundred_variants(page, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    handed = stub_eligibility(monkeypatch)
    row = await opened(page)
    ids = [str(10_000_000 + i) for i in range(100)]
    reads = {i: dict(READ, variant_id=i) for i in ids}
    response = await call(f"/{row['selection_id']}/eligibility", {"variant_ids": ids, "door_reads": reads})
    assert response.status_code == 200, response.text
    assert response.json()["eligible"] == ids and handed == reads


@pytest.mark.parametrize("reads", [[], "x", {"999": READ}, {VARIANT: []}, {VARIANT: "found"}],
                         ids=["list", "string", "unasked-variant", "read-list", "read-string"])
async def test_eligibility_refuses_malformed_reads(page, monkeypatch, reads):
    monkeypatch.setenv(FLAG, "1")
    handed = stub_eligibility(monkeypatch)
    row = await opened(page)
    response = await call(f"/{row['selection_id']}/eligibility", {"variant_ids": [VARIANT], "door_reads": reads})
    assert response.json() == {"error": "invalid_selection_state"} and handed == {}


# ── approve: the real create ───────────────────────────────────────────────────────────────────────────────────


def capture_load(monkeypatch):
    """The create's catalog load (the create suite's stub underneath), recording the `door_read` it was handed."""
    load = reap_routes._load_cart_link_item
    handed = []

    async def recording(*, door_read=None, **kwargs):
        handed.append(door_read)
        return await load(**kwargs)

    monkeypatch.setattr(reap_routes, "_load_cart_link_item", recording)
    return handed


async def test_approve_hands_the_read_to_the_creates_load_without_asking_for_a_gateway_identity(page, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    view = await quoted(page)
    handed = capture_load(monkeypatch)

    async def no_identity_asked(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("the selection's read is admitted by the internal key, not a gateway identity")

    monkeypatch.setattr(door_live, "from_gateway", no_identity_asked)
    response = await call(f"/{view['selection_id']}/approve", dict(approval(view), door_read=READ))
    assert response.status_code == 200, response.text
    assert response.json()["phase"] == "started" and handed == [READ]


async def test_approve_while_off_opens_exactly_as_before(page, monkeypatch):
    monkeypatch.setenv(FLAG, "0")
    view = await quoted(page)
    handed = capture_load(monkeypatch)
    response = await call(f"/{view['selection_id']}/approve", dict(approval(view), door_read=READ))
    assert response.status_code == 200, response.text
    assert handed == [None]


async def test_approve_without_a_read_is_the_call_it_was(page, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    view = await quoted(page)
    handed = capture_load(monkeypatch)
    response = await call(f"/{view['selection_id']}/approve", approval(view))
    assert response.status_code == 200, response.text
    assert handed == [None]


async def test_approve_retry_with_a_newer_read_is_the_same_purchase(page, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    view = await quoted(page)
    capture_load(monkeypatch)
    first = (await call(f"/{view['selection_id']}/approve", dict(approval(view), door_read=READ))).json()
    again = await call(f"/{view['selection_id']}/approve",
                       dict(approval(view), door_read=dict(READ, read_at="2026-12-16T00:01:00Z")))
    assert again.status_code == 200 and again.json()["purchase_id"] == first["purchase_id"]


@pytest.mark.parametrize("bad", [[], "found", 1, None])
async def test_approve_refuses_a_door_read_that_is_not_an_object(page, monkeypatch, bad):
    monkeypatch.setenv(FLAG, "1")
    view = await quoted(page)
    response = await call(f"/{view['selection_id']}/approve", dict(approval(view), door_read=bad))
    assert response.json() == {"error": "invalid_selection_state"}


# ── review of pivota-backend#3159 ─────────────────────────────────────────────────────────────────────────────


def stub_preview(monkeypatch, checked):
    """The REAL `_prepare_link_selection` with its lane gates passed and `_checked_cart_selection` = `checked`."""
    async def nothing(*args, **kwargs):
        return None

    async def resolve(context, host, normalized, market):
        return FACTS["product_key"]

    async def yes(*args, **kwargs):
        return True

    monkeypatch.setattr(door, "_prepare_link_selection", REAL_PREPARE)
    monkeypatch.setattr(door, "_eligible_link_store", nothing)
    monkeypatch.setattr(door, "_unseen_link", nothing)
    monkeypatch.setattr(door, "_a2a_worker_alive", yes)
    monkeypatch.setattr(door, "_a2a_agent_may_run", yes)
    monkeypatch.setattr(door, "_link_rail", lambda: "a2a")
    monkeypatch.setattr(rail_router, "choose_rail", lambda **kwargs: rail_router.RailChoice(
        rail="a2a", basis="orchestrator_selected_rail"))
    monkeypatch.setattr(reap_routes, "_resolve_link_for_agent", resolve)
    monkeypatch.setattr(reap_routes, "_refuse_if_seller_excluded", nothing)
    monkeypatch.setattr(reap_routes, "_checked_cart_selection", checked)


def door_quote_of(unit, *, age_s=0, variant=VARIANT):
    from datetime import datetime, timedelta, timezone

    async def checked(*, door_read=None, variant_id, **kwargs):
        quote = door_live.DoorLiveProof(variant, unit, "USD", datetime.now(timezone.utc) - timedelta(seconds=age_s))
        return {**FACTS, "our_price_minor": 2820, "currency": "USD", "door_quote": quote}, variant_id, "sku"
    return checked


async def test_quote_a_store_quote_past_its_one_minute_window_is_stale_not_the_catalog_price(page, monkeypatch):
    """N2: the answered price is the quote's own (`quoted_unit_minor`, with its 60 s window), never its bare amount."""
    monkeypatch.setenv(FLAG, "1")
    stub_preview(monkeypatch, door_quote_of(2500, age_s=120))
    row = await opened(page)
    response = await call(f"/{row['selection_id']}/quote", {"version": 1, "variant_id": VARIANT, "door_read": READ})
    assert response.json() == {"error": "row_price_stale"}


async def test_quote_the_rail_cap_is_checked_on_the_stores_quoted_price(page, monkeypatch):
    """N2: a catalog price under the cap does not carry a store quote over it (the cap here: USD 100.00)."""
    monkeypatch.setenv(FLAG, "1")
    stub_preview(monkeypatch, door_quote_of(20_000))
    row = await opened(page)
    response = await call(f"/{row['selection_id']}/quote", {"version": 1, "variant_id": VARIANT, "door_read": READ})
    assert response.json() == {"error": "amount_over_limit"}


@pytest.mark.parametrize("stored,quoted_at,answer", [
    (10_000, None, None), (10_001, None, "amount_over_limit"),
    (2_820, 10_001, "amount_over_limit"), (10_001, 10_000, None)])
async def test_eligibility_rules_out_a_price_over_the_rails_limit_as_the_quote_does(
        page, monkeypatch, caplog, stored, quoted_at, answer):
    """The limit here is USD 100.00. The price judged is the quote's: the store's live one where the load took it, else
    the stored one. The option check and the REAL preview get the same catalog answer and say the same."""
    from datetime import datetime, timezone

    async def checked(*, door_read=None, variant_id, **kwargs):
        facts = {**FACTS, "our_price_minor": stored}
        if quoted_at is not None:
            facts["door_quote"] = door_live.DoorLiveProof(variant_id, quoted_at, "USD", datetime.now(timezone.utc))
        return facts, variant_id, "sku"

    monkeypatch.setenv(FLAG, "1")
    stub_preview(monkeypatch, checked)
    row = await opened(page)
    offered = (await call(f"/{row['selection_id']}/eligibility", {"variant_ids": [VARIANT]})).json()
    quoted_as = await call(f"/{row['selection_id']}/quote", {"version": 1, "variant_id": VARIANT, "door_read": READ})
    logged = [r.getMessage() for r in caplog.records if "quote refused" in r.getMessage()]
    if answer is None:
        assert (offered["eligible"], offered["refused"], quoted_as.status_code, logged) == ([VARIANT], {}, 200, [])
    else:
        assert (offered["eligible"], offered["refused"]) == ([], {VARIANT: answer})
        assert quoted_as.json() == {"error": answer}
        assert logged == ["product_selections: quote refused reason=amount_over_limit check=None"]


async def test_eligibility_an_older_store_price_is_no_reason_to_grey_an_option_out(page, monkeypatch):
    """The quote reads the store again, so its one-minute price window is the quote's alone."""
    monkeypatch.setenv(FLAG, "1")
    stub_preview(monkeypatch, door_quote_of(2500, age_s=120))
    row = await opened(page)
    offered = await call(f"/{row['selection_id']}/eligibility", {"variant_ids": [VARIANT], "door_reads": {VARIANT: READ}})
    assert offered.json()["eligible"] == [VARIANT]


async def test_approve_a_retry_from_starting_opens_once_with_the_newer_read(page, monkeypatch):
    """N4: the first open was lost before anything opened (the row stays `starting`); the retry carries a newer read,
    which is what the create's load gets, and one purchase opens."""
    monkeypatch.setenv(FLAG, "1")
    view = await quoted(page)
    real = door._create_attempt

    async def crash(**kwargs):
        raise RuntimeError("the instance went away")

    monkeypatch.setattr(door, "_create_attempt", crash)
    lost = await call(f"/{view['selection_id']}/approve", dict(approval(view), door_read=READ))
    assert (lost.status_code, lost.json()) == (503, {"error": "checkout_outcome_unknown"})
    assert (await ledger.read(selection_id=view["selection_id"], agent_id=AGENT))["phase"] == "starting"
    monkeypatch.setattr(door, "_create_attempt", real)
    handed = capture_load(monkeypatch)
    newer = dict(READ, read_at="2026-12-16T00:01:00Z")
    retry = await call(f"/{view['selection_id']}/approve", dict(approval(view), door_read=newer))
    assert retry.status_code == 200 and retry.json()["phase"] == "started"
    assert handed == [newer]
    assert len(await a2a_rows()) == 1


# ── N3: approve through the REAL catalog loader over a seed whose stored proof has aged out ──────────────────

from tests.a2a_door_live_proof_cases import STALE, found  # noqa: E402
from tests.reap_selection_prepare_cases import (  # noqa: E402
    DOMAIN, PRODUCT, VARIANT as SEED_VARIANT, isolated_prepare_seed_table, seed,
)
from tests.test_agent_product_selections_approve import a2a_rows  # noqa: E402
from db import agent_product_selections as ledger  # noqa: E402

REAL_LOAD = reap_routes._load_cart_link_item
REAL_RESOLVE_VARIANT = reap_routes._resolve_selected_variant_key
REAL_CHECK_PRICED = reap_routes._check_priced_sku
CATALOG = ("catalog_products", "catalog_skus", "catalog_offers", "catalog_merchants")


@pytest.fixture
async def real_catalog(page, monkeypatch):
    """The seed world of tests/reap_selection_prepare_cases.py (one mirror product, one variant, $13.99, its stored
    proof STALE), under the selection approve's REAL create, with the REAL loader, variant resolver and price check."""
    import os

    import sqlalchemy
    from db.catalog import catalog_merchants, catalog_offers, catalog_products, catalog_skus
    from db.database import IS_POSTGRES, database, metadata

    if not IS_POSTGRES:
        engine = sqlalchemy.create_engine((os.getenv("DATABASE_URL") or "").replace("sqlite+aiosqlite://", "sqlite://"))
        metadata.create_all(engine, tables=[catalog_products, catalog_skus, catalog_offers, catalog_merchants],
                            checkfirst=True)
        engine.dispose()
    async def clean():
        for table in CATALOG:
            await database.execute(f"DELETE FROM {table}")
        await database.execute("DELETE FROM tierb_cart_link_eligibility WHERE shop_domain = :d", {"d": DOMAIN})

    await clean()
    async with isolated_prepare_seed_table():
        await seed(monkeypatch, proof_age_days=STALE)

        async def product_key(*args, **kwargs):
            return PRODUCT

        monkeypatch.setattr(reap_routes, "_resolved_product_key", product_key)
        monkeypatch.setattr(reap_routes, "_load_cart_link_item", REAL_LOAD)
        monkeypatch.setattr(reap_routes, "_resolve_selected_variant_key", REAL_RESOLVE_VARIANT)
        monkeypatch.setattr(reap_routes, "_check_priced_sku", REAL_CHECK_PRICED)
        monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, f"{DOMAIN}:US")
        monkeypatch.setenv(FLAG, "1")
        page.stubs.facts["our_price_minor"] = 1399  # the quote (stubbed preview) answers the seed's offer price
        try:
            yield
        finally:
            await clean()


async def seed_quoted(page) -> dict:
    kind, row = await ledger.open_or_get(
        agent_id=AGENT, agent_user_ref_hash="d" * 64, client_reference="chat-seed", gateway_user_ref="usr_fixtureFixture01",
        merchant_domain=DOMAIN, product_url=f"https://{DOMAIN}/products/lip-ink", suggested_variant_id=None,
        now=1_000, expires_at=1_000 + 86_400)
    assert kind == "created"
    response = await call(f"/{row['selection_id']}/quote", {"version": row["version"], "variant_id": SEED_VARIANT})
    assert response.status_code == 200, response.text
    return response.json()


def seed_approval(view, **over):
    return {"version": view["version"], "variant_id": SEED_VARIANT, "unit_minor": 1399, "display_hash": "e" * 64,
            "consent_version": "terms-2026-10", **over}


async def test_real_loader_without_a_read_the_stale_proof_refuses_and_nothing_opens(page, real_catalog):
    view = await seed_quoted(page)
    response = await call(f"/{view['selection_id']}/approve", seed_approval(view))
    assert response.json().get("error") == "row_variant_unverified", response.text
    row = await ledger.read(selection_id=view["selection_id"], agent_id=AGENT)
    assert row["phase"] == "review_required" and await a2a_rows() == []


async def test_real_loader_a_found_read_opens_the_stale_proof_pick(page, real_catalog):
    view = await seed_quoted(page)
    response = await call(f"/{view['selection_id']}/approve", seed_approval(view, door_read=found()))
    assert response.status_code == 200, response.text
    assert response.json()["phase"] == "started"
    assert [r["our_price_minor"] for r in await a2a_rows()] == [1399]


async def test_real_loader_a_store_price_below_the_approved_one_is_price_changed_and_review(page, real_catalog,
                                                                                            monkeypatch):
    """N3: quote 1399; at approve the store says 12.99 and the quote switch takes it as the price; the buyer approved
    13.99, so nothing opens and the buyer is asked again."""
    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_QUOTE_ENABLED_ENV, "1")
    view = await seed_quoted(page)
    response = await call(f"/{view['selection_id']}/approve", seed_approval(view, door_read=found(price_minor=1299)))
    assert response.json().get("error") == "price_changed", response.text
    row = await ledger.read(selection_id=view["selection_id"], agent_id=AGENT)
    assert row["phase"] == "review_required" and await a2a_rows() == []
