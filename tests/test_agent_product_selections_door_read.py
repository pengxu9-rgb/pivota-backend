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
        return {}, variant_id, "sku"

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
