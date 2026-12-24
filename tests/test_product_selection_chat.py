"""services/product_selection_chat.py: the option the buyer names in the chat reaches their open item page, and a purchase
opened from the chat closes that product's open page (AGENT_SELECTION_CHAT_CHOICE_ENABLED, off by default).

The real routes, ledger and create attempt, with the fixtures of the selection routes', approve's and the create's own tests.
The SQLite arm; tests/test_agent_product_selections_postgres.py runs the same tests on Postgres.
"""

from __future__ import annotations

import logging

import pytest

import routes.agent_commerce_purchases as unified_routes
import services.product_selection_chat as chat
from db import agent_product_selections as ledger
from db.buyer_vault import resolve_agent_user_ref_hash
from tests.test_agent_commerce_purchase_create import (  # noqa: F401 - autouse fixtures and the link-lane stubs
    AGENT, BASE, SHOP, USER_REF, VARIANT, _db, _env, _link_policy_stubs, _no_network, _policy_body, client, stubs,
)
from tests.test_agent_product_selections_approve import approval, call, page, quoted  # noqa: F401
from tests.test_agent_product_selections_db import _APPROVAL, _created, _move, isolated_db, race  # noqa: F401
from tests.test_agent_product_selections_routes import AGENT as PARTNER_AGENT
from tests.test_agent_product_selections_routes import BODY, INTERNAL, URL, _app, _call, create, gates  # noqa: F401
from tests.test_agent_product_selections_routes import page as page_headers

ROSE, NUDE = "101", "202"
#: What `normalize_product_url` makes of a link to the fixture's product.
GLOSS = f"{SHOP}/products/gloss"


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(chat.ENABLED_ENV, "1")
    monkeypatch.setenv("AGENT_PRODUCT_SELECTION_ENABLED", "1")


def _naming(variant):
    return {**BODY, "suggested_variant_id": variant, "chosen_in_chat": True}


async def _state(view, body):
    return await _call(_app(), "POST", f"{INTERNAL}/{view['selection_id']}/state", body, page_headers())


# ── the option ─────────────────────────────────────────────────────────


async def test_the_option_named_in_the_chat_is_the_one_the_open_page_shows(on, gates, isolated_db):
    first = (await create()).json()
    drafted = (await _state(first, {"version": 1, "action": "draft", "data": {"picks": ["Nude", None]}})).json()
    told = await create(body=_naming(ROSE))
    assert told.status_code == 200
    assert told.json() == {**first, "suggested_variant_id": ROSE, "version": 3}
    row = await ledger.read(selection_id=first["selection_id"], agent_id=PARTNER_AGENT)
    assert (row["phase"], row["data"], row["offer_expires_at"]) == ("choosing", {"chosen_in_chat": True}, None)
    # The page that still shows the old picks is told, and reads again.
    stale = await _state(drafted, {"version": drafted["version"], "action": "draft", "data": {"picks": ["Nude", "S"]}})
    assert (stale.status_code, stale.json()) == (409, {"error": "selection_stale"})


async def test_the_same_call_again_only_reads_and_never_undoes_what_the_buyer_picked_on_the_page(on, gates, isolated_db):
    first = (await create(body=_naming(ROSE))).json()
    picked = (await _state(first, {"version": 1, "action": "draft", "data": {"picks": ["Nude"]}})).json()
    # The option the shared link carries is not the buyer's word.
    for body in (_naming(ROSE), BODY, {**BODY, "suggested_variant_id": NUDE}, {**_naming(NUDE), "chosen_in_chat": False}):
        assert (await create(body=body)).json() == {**first, "version": 2}
    assert (await ledger.read(selection_id=first["selection_id"], agent_id=PARTNER_AGENT))["data"] == picked["data"]
    # Another option than the chat's last one is news, back and forth too.
    for n, variant in enumerate((NUDE, ROSE), start=3):
        assert (await create(body=_naming(variant))).json() == {**first, "suggested_variant_id": variant, "version": n}


@pytest.mark.parametrize("body, marked", [(_naming(ROSE), True), ({**BODY, "suggested_variant_id": ROSE}, False),
                                          ({**BODY, "chosen_in_chat": True}, False), (BODY, False)])
async def test_a_new_page_knows_the_chats_word_from_the_links_own_variant(on, gates, isolated_db, body, marked):
    first = (await create(body=body)).json()
    row = await ledger.read(selection_id=first["selection_id"], agent_id=PARTNER_AGENT)
    assert row["data"] == ({"chosen_in_chat": True} if marked else None)
    # The buyer's first pick on the page replaces the marker.
    picked = (await _state(first, {"version": 1, "action": "draft", "data": {"picks": ["Nude"]}})).json()
    assert picked["data"] == {"picks": ["Nude"]}


async def test_a_quote_the_buyer_saw_for_the_old_option_cannot_be_approved_any_more(on, page):  # noqa: F811
    view = await quoted(page)
    row = await ledger.read(selection_id=view["selection_id"], agent_id=AGENT)
    told = await chat.said(row, NUDE, now=1_010)
    assert (told["phase"], told["suggested_variant_id"], told["data"], told["offer_expires_at"]) == (
        "choosing", NUDE, {"chosen_in_chat": True}, None)
    resp = await call(f"/{view['selection_id']}/approve", approval(view))
    assert (resp.status_code, resp.json()) == (409, {"error": "selection_stale"})
    assert not page.stubs.clicks


async def test_after_the_buyers_approval_the_chat_changes_nothing(on, page):  # noqa: F811
    view = await quoted(page)
    before = await ledger.read(selection_id=view["selection_id"], agent_id=AGENT)
    assert (await call(f"/{view['selection_id']}/approve", approval(view))).status_code == 200
    row = await ledger.read(selection_id=view["selection_id"], agent_id=AGENT)
    assert row["phase"] == "started"
    # Read before the approval, told after it: answered as it is now.
    for read in (row, before):
        assert await chat.said(read, NUDE, now=1_010) == row


@pytest.mark.parametrize("phase", ["starting", "closed", "expired", "review_required"])
async def test_only_a_selection_the_buyer_can_still_choose_on_takes_it(on, isolated_db, phase):
    row = await _created(suggested_variant_id=NUDE)
    if phase == "closed":
        row = await _move(row, "closed")
    elif phase != "expired":
        row = await _move(await _move(row, "verified", offer_expires_at=2_000), "starting", approval=_APPROVAL)
        if phase == "review_required":
            row = await _move(row, "review_required")
    told = await chat.said(row, ROSE, now=row["expires_at"] if phase == "expired" else 1_200)
    if phase == "review_required":
        assert (told["phase"], told["suggested_variant_id"], told["version"]) == ("choosing", ROSE, row["version"] + 1)
    else:
        assert told == row


async def test_an_approval_and_the_chat_at_once_have_one_winner(on, isolated_db):
    for n in range(6):
        row = await _created(client_reference=f"chat-{n}")
        row = await _move(row, "verified", offer_expires_at=2_000)
        approved, told = await race(_move(row, "starting", approval=_APPROVAL), chat.said(row, ROSE, now=1_100))
        now = await ledger.read(selection_id=row["selection_id"], agent_id=row["agent_id"])
        if approved is None:
            assert (now["phase"], now["suggested_variant_id"]) == ("choosing", ROSE)
        else:
            assert (now["phase"], now["suggested_variant_id"], told["phase"]) == ("starting", None, "starting")


async def test_the_same_option_twice_at_once_moves_the_page_once_and_a_repeated_call_writes_nothing(on, isolated_db, monkeypatch):
    row = await _created()
    told = await race(chat.said(row, ROSE, now=1_100), chat.said(row, ROSE, now=1_100))
    assert [(r["suggested_variant_id"], r["version"]) for r in told] == [(ROSE, 2), (ROSE, 2)]

    async def never(**_):
        pytest.fail("a status call wrote")

    monkeypatch.setattr(ledger, "choose_in_chat", never)
    assert await chat.said(told[0], ROSE, now=1_200) == told[0]


async def test_another_buyers_or_agents_selection_is_never_moved(on, gates, isolated_db):
    first = (await create()).json()
    other = (await create(_app(buyer="buyer-2"), body=_naming(ROSE))).json()
    assert other["selection_id"] != first["selection_id"]
    assert (await create()).json() == first
    assert await ledger.choose_in_chat(selection_id=first["selection_id"], agent_id="agent_other", variant_id=ROSE, now=1_100) is None


@pytest.mark.parametrize("value", ["true", 1, None, {}])
async def test_the_chats_word_is_a_boolean_on_or_off(on, gates, isolated_db, monkeypatch, value):
    for switch in ("1", "0"):
        monkeypatch.setenv(chat.ENABLED_ENV, switch)
        resp = await create(body={**_naming(ROSE), "chosen_in_chat": value})
        assert (resp.status_code, resp.json()) == (400, {"error": "invalid_request"})


@pytest.mark.parametrize("bad", [dict(selection_id="sel_1"), dict(agent_id=""), dict(variant_id="0"), dict(variant_id="1;"), dict(now=0)])
async def test_a_malformed_choice_writes_nothing(isolated_db, bad):
    row = await _created()
    assert await ledger.choose_in_chat(**{**dict(selection_id=row["selection_id"], agent_id=row["agent_id"], variant_id=ROSE, now=1_100), **bad}) is None
    assert await ledger.read(selection_id=row["selection_id"], agent_id=row["agent_id"]) == row


# ── the purchase from the chat ─────────────────────────────────────────


async def _start(client, stubs, monkeypatch, **over):  # noqa: F811
    _link_policy_stubs(monkeypatch)
    resp = await client.post(BASE, {**_policy_body(), **over})
    return resp


async def _pages(**over):
    """This buyer's open item pages: the product's, under both host spellings, and what must stay open."""
    owner = await resolve_agent_user_ref_hash(AGENT, USER_REF)
    mine = dict(agent_id=AGENT, agent_user_ref_hash=owner, merchant_domain=SHOP, product_url=f"https://{SHOP}/products/gloss", **over)
    www = dict(mine, merchant_domain=f"www.{SHOP}", product_url=f"https://www.{SHOP}/products/gloss")
    closing = [await _created(**{**mine, "client_reference": "a"}), await _created(**{**www, "client_reference": "b"})]
    closing.append(await _move(await _created(**{**mine, "client_reference": "c"}), "verified", offer_expires_at=2_000))
    staying = [
        await _created(**{**mine, "client_reference": "d", "product_url": f"https://{SHOP}/products/gloss-2"}),
        await _created(**{**mine, "client_reference": "a", "agent_user_ref_hash": "9" * 64}),
        await _created(**{**mine, "client_reference": "a", "agent_id": "agent_other"}),
        await _created(client_reference="e", agent_user_ref_hash=owner, agent_id=AGENT),
        await _move(await _move(await _created(**{**mine, "client_reference": "f"}), "verified", offer_expires_at=2_000),
                    "starting", approval=_APPROVAL),
    ]
    return closing, staying


async def _now(rows):
    return [await ledger.read(selection_id=r["selection_id"], agent_id=r["agent_id"]) for r in rows]


@pytest.mark.parametrize("path", ["/products/", "/collections/lips/products/", "/en-us/products/"])
async def test_a_purchase_from_the_chat_closes_that_products_open_pages_only(on, client, stubs, isolated_db, monkeypatch, path):  # noqa: F811
    closing, staying = await _pages()
    link = _policy_body()["product_url"].replace("/products/", path)
    assert (await _start(client, stubs, monkeypatch, product_url=link)).status_code == 202
    for before, row in zip(closing, await _now(closing)):
        assert (row["phase"], row["data"], row["offer_expires_at"], row["version"]) == (
            "closed", {"closed_by": "chat"}, None, before["version"] + 1)
    assert await _now(staying) == staying


async def test_a_page_opened_after_the_purchase_is_not_closed_by_the_same_call_again(on, client, stubs, isolated_db, monkeypatch):  # noqa: F811
    assert (await _start(client, stubs, monkeypatch)).status_code == 202
    closing, _ = await _pages()
    assert (await _start(client, stubs, monkeypatch)).status_code == 202
    assert await _now(closing) == closing


async def test_a_refused_purchase_closes_nothing(on, client, stubs, isolated_db, monkeypatch):  # noqa: F811
    closing, staying = await _pages()
    assert (await _start(client, stubs, monkeypatch, expected_unit_price_minor=1)).status_code == 409
    assert await _now(closing + staying) == closing + staying


async def test_a_purchase_that_cannot_be_read_back_closes_nothing(on, client, stubs, isolated_db, monkeypatch):  # noqa: F811
    """The open's own answer when it is not the accepted purchase: the agent was told of none, so the page stays."""
    closing, staying = await _pages()

    async def gone(**_):
        return None

    monkeypatch.setattr(unified_routes.a2a_purchase_view, "owner_view", gone)
    assert (await _start(client, stubs, monkeypatch)).status_code == 404
    assert len(stubs.clicks) == 1  # it came as far as the open itself
    assert await _now(closing + staying) == closing + staying


async def test_the_pages_own_approval_closes_no_other_page(on, page, isolated_db):  # noqa: F811
    view = await quoted(page)
    other = await _created(agent_id=AGENT, agent_user_ref_hash="d" * 64, client_reference="other", merchant_domain=SHOP,
                           product_url=f"https://{SHOP}/products/gloss")
    assert (await call(f"/{view['selection_id']}/approve", approval(view))).status_code == 200
    assert await _now([other]) == [other]


async def test_a_close_that_fails_never_fails_the_purchase_and_quotes_nothing(on, client, stubs, isolated_db, monkeypatch, caplog):  # noqa: F811
    async def boom(**kwargs):
        raise RuntimeError(f"bind values {kwargs}")

    monkeypatch.setattr(ledger, "close_for_product", boom)
    with caplog.at_level(logging.DEBUG):
        assert (await _start(client, stubs, monkeypatch)).status_code == 202
    assert "close after a purchase failed error_type=RuntimeError" in caplog.text and "bind values" not in caplog.text


@pytest.mark.parametrize("product", [None, "", SHOP, f"{SHOP}/pages/gloss", f"{SHOP}/products/", f"{SHOP}/products/a/b",
                                     f"{SHOP}/products/gl%6fss", "products/gloss"])
async def test_a_link_that_names_no_such_page_reads_nothing(on, monkeypatch, product):
    async def never(**_):
        pytest.fail("the table was read")

    monkeypatch.setattr(ledger, "close_for_product", never)
    await chat.close_open_pages(agent_id=AGENT, agent_user_ref_hash="d" * 64, product=product)


# ── off ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", [chat.ENABLED_ENV, "AGENT_PRODUCT_SELECTION_ENABLED"])
@pytest.mark.parametrize("value", [None, "", "0", "off"])
async def test_nothing_happens_without_both_switches(on, isolated_db, monkeypatch, name, value):
    async def never(**_):
        pytest.fail("the table was read")

    row = await _created()
    monkeypatch.setenv(name, value) if value is not None else monkeypatch.delenv(name)
    for write in ("close_for_product", "choose_in_chat", "read"):
        monkeypatch.setattr(ledger, write, never)
    assert chat.enabled() is False
    assert await chat.said(row, ROSE, now=1_100) is row
    await chat.close_open_pages(agent_id=row["agent_id"], agent_user_ref_hash=row["agent_user_ref_hash"], product="shop.example/products/glow-serum")


async def test_off_the_create_answers_as_it_did(gates, isolated_db, monkeypatch):
    monkeypatch.delenv(chat.ENABLED_ENV, raising=False)
    first = (await create()).json()
    assert (await create(body=_naming(ROSE))).json() == first
    # The field itself is known either way, so the backend can be switched first and the gateway after it.
    other = await create(body={**_naming(ROSE), "client_reference": "another"})
    assert other.status_code == 201
    assert (await ledger.read(selection_id=other.json()["selection_id"], agent_id=PARTNER_AGENT))["data"] is None
