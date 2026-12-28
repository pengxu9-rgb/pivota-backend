"""The `door_live` variant proof on the A2A cart-link create (services/a2a_door_live_proof.py).

Shared by the real SQLite and PostgreSQL collectors (test_a2a_door_live_proof*.py). The catalog, seed, proof and
eligibility reads are real; only auth is fixture-controlled and the route suites' network ban stays in force. The
fixture is the selection-prepare suite's: one seed, one mirror product, one named variant, $13.99.

THE CONTRACT. tests/fixtures/a2a_door_read/*.json are the gateway's own `door_read` blocks, byte for byte: PIVOTA-Agent
tests/start_purchase_door_read.node.test.cjs proves its REAL reader produces exactly these bytes from a store's
lookup_catalog answer, and pins the same sha256s. Here the same bytes go through the REAL A2A create. Only `read_at`
is moved to now (a read is minutes old at most); every other field is posted as the gateway produced it.

The A2A door is stopped by a 1-cent cap AFTER its catalog load (`amount_over_limit`), so reaching that answer is the
proof the load accepted the variant; every refusal here is decided at the load, before anything opens.

WHO MAY SEND ONE. A read counts only with the gateway's identity token (services/a2a_door_live_proof.py
`from_gateway`). `create` sends one the way the gateway does, a Google-shaped RS256 token signed by a key made here;
the REAL verifier (utils/gateway_oidc_auth.py) checks it against that key through its one certs seam, so nothing here
touches the network and every identity refusal below is the real verifier's.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from db.database import database
import routes.agent_commerce_reap as reap
import services.a2a_door_live_proof as door_live
import services.reap_agentic_purchase as svc
import utils.gateway_oidc_auth as oidc
from reap_merchant_item_ref_cases import DOOR, a2a_door, door_mounted  # noqa: F401  (door_mounted is a fixture)
from reap_selection_prepare_cases import (  # noqa: F401  (prepare_seed_cleanup is an autouse fixture)
    BASE, DOMAIN, PRODUCT, SEED, SKU, VARIANT, body, create_body, error, prepare_seed_cleanup, seed,
)

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "a2a_door_read")
#: The gateway's pins (PIVOTA-Agent tests/start_purchase_door_read.node.test.cjs): the same bytes on both sides.
GOLDEN_SHA256 = {
    "found.json": "916580e17985de48841c2b1be53d325993454714c613ece5a38e5d99b175b09b",
    "not_found.json": "a62f7d73814ae349aa9a2be88108d8a9d84055f87ad9ea89495268111092f79b",
}
FLAG = door_live.A2A_DOOR_LIVE_PROOF_ENABLED_ENV
STALE = 8  # days: the stored proof has aged out (its limit is 7), the world the door read exists for

# ── the gateway's identity, minted here and checked by the REAL verifier ─────────────────────────────────
AUDIENCE = "https://backend.example"  # the PURCHASE channel's audience
OPS_AUDIENCE = "https://ops.backend.example"  # the ops gate's: a different audience, on purpose
GATEWAY_SA = "sa-gateway@project.example.iam.gserviceaccount.com"
OTHER_SA = "sa-worker@project.example.iam.gserviceaccount.com"
KID = "door-live-test-kid"
IDH = door_live.GATEWAY_IDENTITY_HEADER
_KEYS = {}


def _pem(name):
    if name not in _KEYS:
        _KEYS[name] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key = _KEYS[name]
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                           serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return private, public


def mint(*, key="gateway", kid=KID, **claims):
    """A Google-shaped RS256 identity token; any claim overridden (None drops it)."""
    from google.auth import crypt
    from google.auth import jwt as google_jwt
    now = int(time.time())
    payload = {"iss": "https://accounts.google.com", "aud": AUDIENCE, "sub": "1", "email": GATEWAY_SA,
               "email_verified": True, "iat": now - 30, "exp": now + 3600}
    payload.update(claims)
    payload = {k: v for k, v in payload.items() if v is not None}
    signer = crypt.RSASigner.from_string(_pem(key)[0], kid)
    return google_jwt.encode(signer, payload, header={"kid": kid}).decode()


@pytest.fixture(autouse=True)
def gateway_identity(monkeypatch):
    """The verifier armed for the gateway's account, its certs served from this process and COUNTED."""
    fetched = []

    def certs(url):
        fetched.append(url)
        return {KID: _pem("gateway")[1]}

    def no_network(*a, **k):  # pragma: no cover - must never run
        raise AssertionError("the outbound certs transport was used")
    monkeypatch.setenv(oidc.PURCHASE_AUDIENCE_ENV, AUDIENCE)
    monkeypatch.setenv(oidc.PURCHASE_SERVICE_ACCOUNTS_ENV, GATEWAY_SA)
    monkeypatch.setenv(oidc.AUDIENCE_ENV, OPS_AUDIENCE)  # the ops gate armed too, as in production
    monkeypatch.setenv(oidc.SERVICE_ACCOUNTS_ENV, GATEWAY_SA)
    monkeypatch.setattr(oidc, "_http_fetch_certs", certs)
    monkeypatch.setattr(oidc, "_certs_request", no_network, raising=False)
    oidc._reset_warn_state_for_test()
    oidc._reset_certs_cache_for_test()
    yield fetched
    oidc._reset_warn_state_for_test()
    oidc._reset_certs_cache_for_test()


_GATEWAY = object()


def golden(name):
    with open(os.path.join(FIXTURES, name), "rb") as fh:
        raw = fh.read()
    assert hashlib.sha256(raw).hexdigest() == GOLDEN_SHA256[name], f"{name} drifted from the gateway's bytes"
    read = json.loads(raw)
    read["read_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return read


def found(**changes):
    read = golden("found.json")
    read.update(changes)
    return read


def without(read, key):
    read = copy.deepcopy(read)
    read.pop(key)
    return read


async def witness(client):
    """The prepare witness of the fixture's selection, as a door holds it. Built from the fixture, not prepared: prepare
    reads the stored proof, and these cases age it out on purpose."""
    return {"merchant_domain": DOMAIN, "product_key": PRODUCT, "variant_id": VARIANT, "variant_key": SKU,
            "quantity": 1, "unit_price_minor": 1399, "currency": "USD"}


async def test_the_witness_is_what_prepare_gives_while_the_stored_proof_is_fresh(client, monkeypatch):
    await seed(monkeypatch)
    prepared = await client.post(BASE, json=body())
    assert prepared.status_code == 200, prepared.text
    selection = prepared.json()["selection"]
    assert {k: selection[k] for k in await witness(client)} == await witness(client)


async def create(client, monkeypatch, *, door_read=None, key="door-live", by="variant_id", identity=_GATEWAY,
                 headers=None, cap="USD:1", expected=1399, currency="USD", quantity=1):
    """The A2A create as the gateway sends it: a read goes WITH the gateway's identity token unless `identity` says
    otherwise (None: no token; a string: that header value)."""
    from services.payment_orchestration import router as rail_router

    selected = dict(await witness(client), unit_price_minor=expected, currency=currency, quantity=quantity)
    request = create_body(selected, key, by=by)
    sent = dict(headers or {})
    if door_read is not None:
        request["door_read"] = door_read
        if identity is _GATEWAY:
            sent[IDH] = mint()
        elif identity is not None:
            sent[IDH] = identity
    # a2a_door's own setup (reap_merchant_item_ref_cases.py), with headers.
    monkeypatch.setenv("PAYMENT_ORCHESTRATOR_ENABLED", "1")
    monkeypatch.setenv("AGENT_PURCHASE_LEDGER_ENABLED", "1")
    monkeypatch.setenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, cap)
    monkeypatch.setattr(rail_router, "choose_rail", lambda **kwargs: rail_router.RailChoice(
        rail="a2a", basis="orchestrator_selected_rail"))
    return await client.post(DOOR, json=request, headers=sent)


def test_the_fixtures_are_the_gateways_bytes():
    for name in GOLDEN_SHA256:
        golden(name)


# ── off: exactly as before ───────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [None, "", "0", "off", "no"])
async def test_off_a_door_read_is_ignored_and_the_stored_proof_decides(client, monkeypatch, door_mounted, value):
    if value is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, value)
    await seed(monkeypatch, proof_age_days=STALE)
    called = []
    monkeypatch.setattr(door_live, "prove", lambda *a, **k: called.append(1))
    baseline = await create(client, monkeypatch, key="off-none")
    assert error(baseline) == "row_variant_unverified", baseline.text
    for i, read in enumerate([found(), golden("not_found.json"), "not an object", {"source": "x"}]):
        r = await create(client, monkeypatch, door_read=read, key=f"off-{i}")
        assert error(r) == "row_variant_unverified", r.text
    assert called == []


async def test_off_a_live_negative_is_ignored_too(client, monkeypatch, door_mounted):
    monkeypatch.delenv(FLAG, raising=False)
    await seed(monkeypatch)
    r = await create(client, monkeypatch, door_read=golden("not_found.json"))
    assert error(r) == "amount_over_limit", r.text


# ── on: the store's answer decides ───────────────────────────────────────────────────────────────────────

async def test_on_a_found_read_proves_the_variant_the_stored_proof_could_not(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    assert error(await create(client, monkeypatch, key="on-silent")) == "row_variant_unverified"
    r = await create(client, monkeypatch, door_read=found(), key="on-found")
    assert error(r) == "amount_over_limit", r.text


@pytest.mark.parametrize("age", [0, STALE], ids=["fresh-stored-proof", "stale-stored-proof"])
async def test_on_a_live_negative_wins_over_any_stored_proof(client, monkeypatch, door_mounted, age):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=age)
    for i, read in enumerate([golden("not_found.json"), found(available=False)]):
        r = await create(client, monkeypatch, door_read=read, key=f"neg-{age}-{i}")
        assert error(r) == "row_variant_unverified", r.text


async def test_on_silence_leaves_the_stored_proof_in_charge(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch)
    r = await create(client, monkeypatch)
    assert error(r) == "amount_over_limit", r.text


async def test_on_the_store_host_folds_one_www_only(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=found(host="www." + DOMAIN))
    assert error(r) == "amount_over_limit", r.text


# One bad field per case: each is refused at the load, before anything opens.
BAD = [
    ("host-subdomain", {"host": "uk." + DOMAIN}, "row_variant_unverified"),
    ("host-lookalike", {"host": "not" + DOMAIN}, "row_variant_unverified"),
    ("host-longer", {"host": DOMAIN + ".invalid"}, "row_variant_unverified"),
    ("host-two-www", {"host": "www.www." + DOMAIN}, "row_variant_unverified"),
    ("host-upper", {"host": DOMAIN.upper()}, "row_variant_unverified"),
    ("host-url", {"host": "https://" + DOMAIN}, "row_variant_unverified"),
    ("market", {"market": "SG"}, "row_variant_unverified"),
    ("market-lower", {"market": "us"}, "row_variant_unverified"),
    ("variant-other", {"variant_id": "40000000000002"}, "row_variant_unverified"),
    ("variant-gid", {"variant_id": "gid://shopify/ProductVariant/" + VARIANT}, "row_variant_unverified"),
    ("variant-int", {"variant_id": int(VARIANT)}, "row_variant_unverified"),
    ("source", {"source": "products_js_v1"}, "row_variant_unverified"),
    ("outcome", {"outcome": "maybe"}, "row_variant_unverified"),
    ("handle-other", {"product_handle": "other-product"}, "row_variant_unverified"),
    ("handle-unnormalized", {"product_handle": "Lip-Ink"}, "row_variant_unverified"),
    ("handle-none", {"product_handle": None}, "row_variant_unverified"),
    ("available-string", {"available": "true"}, "row_variant_unverified"),
    ("available-one", {"available": 1}, "row_variant_unverified"),
    ("price-string", {"price_minor": "1399"}, "row_variant_unverified"),
    ("price-float", {"price_minor": 1399.0}, "row_variant_unverified"),
    ("price-bool", {"price_minor": True}, "row_variant_unverified"),
    ("price-zero", {"price_minor": 0}, "row_variant_unverified"),
    ("currency-lower", {"currency": "usd"}, "row_variant_unverified"),
    ("currency-other", {"currency": "SGD"}, "row_currency_mismatch"),
    ("price-higher", {"price_minor": 1400}, "row_price_stale"),
    ("price-lower", {"price_minor": 1398}, "row_price_stale"),
]


@pytest.mark.parametrize("change,code", [(c, code) for _id, c, code in BAD], ids=[i for i, _c, _code in BAD])
async def test_on_a_read_that_is_not_about_this_purchase_is_refused(client, monkeypatch, door_mounted, change, code):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=found(**change))
    assert error(r) == code, r.text
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


@pytest.mark.parametrize("key", ["source", "host", "market", "variant_id", "outcome", "read_at", "product_handle",
                                 "available", "price_minor", "currency"])
async def test_on_a_read_missing_any_field_is_refused(client, monkeypatch, door_mounted, key):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=without(found(), key))
    assert error(r) == "row_variant_unverified", r.text


def _at(delta):
    return (datetime.now(timezone.utc) + delta).isoformat().replace("+00:00", "Z")


@pytest.mark.parametrize("read_at", [
    # Callables: computed when the case RUNS (collection can be minutes earlier on a full sweep).
    lambda: _at(-timedelta(seconds=door_live.DOOR_READ_MAX_AGE_S + 30)),
    lambda: _at(timedelta(seconds=door_live.DOOR_READ_FUTURE_SKEW_S + 30)),
    lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),  # no zone
    lambda: "2026-12-11 15:00:00Z",  # not ISO-8601's T
    lambda: "yesterday",
    lambda: 1796995523,
], ids=["too-old", "future", "naive", "space", "word", "epoch-int"])
async def test_on_a_read_that_is_not_fresh_is_refused(client, monkeypatch, door_mounted, read_at):
    read_at = read_at()
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=found(read_at=read_at))
    assert error(r) == "row_variant_unverified", r.text


@pytest.mark.parametrize("read", [[], "found", 1, True])
async def test_on_a_read_that_is_not_an_object_is_refused(client, monkeypatch, door_mounted, read):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=read)
    assert error(r) == "row_variant_unverified", r.text


async def test_on_a_seed_page_naming_no_product_cannot_bind_the_read(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await database.execute("UPDATE external_product_seeds SET destination_url = :u WHERE id = :id",
                           {"u": f"https://{DOMAIN}/pages/lip-ink", "id": SEED})
    refusals = []
    real_prove = door_live.prove

    def spy(*a, **k):
        try:
            return real_prove(*a, **k)
        except svc.PurchaseRefused as exc:
            refusals.append(exc.args)
            raise
    monkeypatch.setattr(door_live, "prove", spy)
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) == "row_variant_unverified", r.text
    # It is the HANDLE check that refused (the seed names no product), not an earlier one.
    assert len(refusals) == 1 and "another product" in " ".join(map(str, refusals[0])), refusals
    assert door_live.seed_product_handle({"destination_url": f"https://{DOMAIN}/pages/lip-ink"}) is None


async def test_on_a_create_that_names_no_variant_id_reads_no_door(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    called = []
    monkeypatch.setattr(door_live, "prove", lambda *a, **k: called.append(1))
    r = await create(client, monkeypatch, door_read=found(), by="variant_key")
    assert error(r) == "row_variant_unverified", r.text
    assert called == []


async def test_the_reap_route_never_reads_a_door_read(client, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    called = []
    monkeypatch.setattr(door_live, "prove", lambda *a, **k: called.append(1))
    request = create_body(await witness(client), "reap-route", by="variant_id")
    request["door_read"] = found()
    r = await client.post("/agent/v2/commerce/reap/purchases", json=request)
    assert error(r) == "row_variant_unverified", r.text
    assert called == []


async def test_a_door_read_is_not_part_of_the_idempotency_fingerprint(client, monkeypatch, door_mounted):
    """A retry of an unknown outcome carries a NEWER read: it must hash as the same request and replay."""
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch)
    seen = []

    async def capture(**kwargs):
        seen.append(kwargs["request_hash"])
        raise svc.PurchaseRefused("idempotency_conflict")
    monkeypatch.setattr(reap, "_replayed_purchase_id", capture)
    base = create_body(await witness(client), "same-key", by="variant_id")
    for read in (None, found(), found(read_at=_at(timedelta(seconds=-5))), golden("not_found.json")):
        request = dict(base)
        if read is not None:
            request["door_read"] = read
        await a2a_door(client, monkeypatch, request)
    assert len(seen) == 4 and len(set(seen)) == 1


# ── the windows, pinned ──────────────────────────────────────────────────────────────────────────────────

def test_the_read_windows_are_five_minutes_old_and_one_minute_ahead():
    assert door_live.DOOR_READ_MAX_AGE_S == 300
    assert door_live.DOOR_READ_FUTURE_SKEW_S == 60


@pytest.mark.parametrize("seconds,ok", [(-290, True), (-310, False), (50, True), (70, False)],
                         ids=["290s-old", "310s-old", "50s-ahead", "70s-ahead"])
async def test_on_the_read_windows_at_their_edges(client, monkeypatch, door_mounted, seconds, ok):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=found(read_at=_at(timedelta(seconds=seconds))), key=f"edge-{seconds}")
    assert error(r) == ("amount_over_limit" if ok else "row_variant_unverified"), r.text


# ── past the cap: the purchase a door read opens ─────────────────────────────────────────────────────────

async def _ledgers_ready():
    """The purchase tables a create past the cap writes (the SQLite harness has them; a bare PG database may not)."""
    from db.a2a_rail_ledger import ensure_a2a_rail_schema
    from db.agent_purchase_ledger import ensure_agent_purchase_schema
    await ensure_agent_purchase_schema()
    await ensure_a2a_rail_schema()


async def _title_the_stored_proof(title, variant=VARIANT):
    raw = await database.fetch_val("SELECT seed_data FROM external_product_seeds WHERE id = :id", {"id": SEED})
    data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    data["snapshot"]["shopify_cart_proof"].update({"variant_title": title, "variant_id": variant})
    await database.execute("UPDATE external_product_seeds SET seed_data = :d WHERE id = :id",
                           {"d": json.dumps(data), "id": SEED})
    await _ledgers_ready()


async def test_on_a_door_read_opens_the_purchase_with_its_cart_link_and_the_stored_title(client, monkeypatch,
                                                                                          door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await _title_the_stored_proof("07 Zq Shade")
    r = await create(client, monkeypatch, door_read=found(), key="past-cap", cap="USD:100000")
    assert r.status_code in (200, 201, 202), r.text
    body = r.json()
    assert body.get("variant_title") == "07 Zq Shade", body
    row = await database.fetch_one(
        "SELECT checkout_url FROM a2a_rail_purchases ORDER BY created_at DESC LIMIT 1")
    assert row is not None and f"{VARIANT}:1" in str(row["checkout_url"]) and DOMAIN in str(row["checkout_url"]), row


async def test_on_a_stored_title_for_another_variant_is_not_shown(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await _title_the_stored_proof("09 Other Shade", variant="40000000000999")
    r = await create(client, monkeypatch, door_read=found(), key="past-cap-other", cap="USD:100000")
    assert r.status_code in (200, 201, 202), r.text
    assert r.json().get("variant_title") is None, r.json()


def test_the_stored_title_is_display_text_for_the_same_variant_only():
    data = {"snapshot": {"shopify_cart_proof": {"variant_id": VARIANT, "variant_title": " 07\u202e Ink "}}}
    assert door_live.stored_variant_title(data, VARIANT) == "07 Ink"
    assert door_live.stored_variant_title(data, int(VARIANT)) == "07 Ink"
    assert door_live.stored_variant_title(data, "40000000000999") is None
    assert door_live.stored_variant_title(data, None) is None
    assert door_live.stored_variant_title({}, VARIANT) is None
    assert door_live.stored_variant_title("not a mapping", VARIANT) is None


# ── who may send a read: only the gateway ────────────────────────────────────────────────────────────────
# Any agent holding a key can post to this route. Without the gateway's identity a read is IGNORED, never refused:
# the stored proof decides exactly as if none had been sent, so a forged fresh `found` cannot stand in for a stale
# proof, and a forged negative cannot block a good one either.

async def test_identity_a_forged_found_read_without_the_gateway_token_buys_nothing(client, monkeypatch, door_mounted,
                                                                                  gateway_identity):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    called = []
    monkeypatch.setattr(door_live, "prove", lambda *a, **k: called.append(1))
    r = await create(client, monkeypatch, door_read=found(), identity=None, key="forged-none")
    assert error(r) == "row_variant_unverified", r.text
    assert called == []
    assert gateway_identity == []  # no token: nothing verified, nothing fetched


async def test_identity_a_forged_negative_without_the_gateway_token_blocks_nothing(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch)
    r = await create(client, monkeypatch, door_read=golden("not_found.json"), identity=None)
    assert error(r) == "amount_over_limit", r.text


def _bad_tokens():
    now = int(time.time())
    return {
        "other-service-account": lambda: mint(email=OTHER_SA),
        "other-audience": lambda: mint(aud="https://elsewhere.example"),
        "audience-trailing-slash": lambda: mint(aud=AUDIENCE + "/"),
        "other-issuer": lambda: mint(iss="https://issuer.example"),
        "email-unverified": lambda: mint(email_verified=False),
        "email-verified-truthy": lambda: mint(email_verified="true"),
        "no-email": lambda: mint(email=None),
        "expired": lambda: mint(iat=now - 7200, exp=now - 3600),
        "not-yet-valid": lambda: mint(iat=now + 3600, exp=now + 7200),
        "other-signing-key": lambda: mint(key="stranger"),
        "unknown-kid": lambda: mint(kid="other-kid"),
        "garbage": lambda: "not.a.token",
        "empty": lambda: " ",
        "oversized": lambda: "a" * 9000,
    }


@pytest.mark.parametrize("bad", list(_bad_tokens()))
async def test_identity_a_token_that_is_not_the_gateways_is_no_identity(client, monkeypatch, door_mounted, bad):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=found(), identity=_bad_tokens()[bad](), key=f"bad-{bad}")
    assert error(r) == "row_variant_unverified", r.text


async def test_identity_the_gateway_token_anywhere_but_its_own_header_is_no_identity(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    for i, header in enumerate(["Authorization", "X-Pivota-Gateway", "X-Gateway-Identity"]):
        value = f"Bearer {mint()}" if header == "Authorization" else mint()
        r = await create(client, monkeypatch, door_read=found(), identity=None, headers={header: value},
                         key=f"elsewhere-{i}")
        assert error(r) == "row_variant_unverified", r.text


@pytest.mark.parametrize("unset", [oidc.PURCHASE_AUDIENCE_ENV, oidc.PURCHASE_SERVICE_ACCOUNTS_ENV, "both"])
async def test_identity_with_the_verifier_unconfigured_no_token_counts(client, monkeypatch, door_mounted, unset,
                                                                       gateway_identity):
    monkeypatch.setenv(FLAG, "1")
    for env in ([oidc.PURCHASE_AUDIENCE_ENV, oidc.PURCHASE_SERVICE_ACCOUNTS_ENV] if unset == "both" else [unset]):
        monkeypatch.delenv(env, raising=False)
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) == "row_variant_unverified", r.text
    assert gateway_identity == []


# ── the purchase channel is not the ops gate ─────────────────────────────────────────────────────────────

async def test_identity_an_ops_token_never_vouches_for_a_purchase(client, monkeypatch, door_mounted, gateway_identity):
    """A token minted for the ops read (its audience) is refused here, though the ops gate itself would take it."""
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    ops_token = mint(aud=OPS_AUDIENCE)
    assert oidc.verify_gateway_identity(ops_token)["role"] == oidc.GATEWAY_IDENTITY_ROLE  # the ops gate: unchanged
    r = await create(client, monkeypatch, door_read=found(), identity=ops_token, key="ops-token")
    assert error(r) == "row_variant_unverified", r.text


async def test_identity_with_only_the_ops_gate_configured_no_token_counts(client, monkeypatch, door_mounted,
                                                                           gateway_identity):
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.delenv(oidc.PURCHASE_AUDIENCE_ENV, raising=False)
    monkeypatch.delenv(oidc.PURCHASE_SERVICE_ACCOUNTS_ENV, raising=False)
    monkeypatch.setenv(oidc.AUDIENCE_ENV, AUDIENCE)  # the ops gate on the very audience the token names
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) == "row_variant_unverified", r.text
    assert gateway_identity == []


@pytest.mark.parametrize("ops", [AUDIENCE, AUDIENCE + "/", AUDIENCE.upper().replace("HTTPS", "https"),
                                 AUDIENCE + ":443"], ids=["same", "trailing-slash", "upper-host", "default-port"])
async def test_identity_a_purchase_audience_shared_with_the_ops_gate_disables_the_channel(
        client, monkeypatch, door_mounted, gateway_identity, ops):
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv(oidc.AUDIENCE_ENV, ops)
    await seed(monkeypatch, proof_age_days=STALE)
    assert oidc.purchase_gateway_identity_enabled() is False
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) == "row_variant_unverified", r.text
    assert gateway_identity == []


@pytest.mark.parametrize("purchase,accounts,ops,want", [
    ("https://backend.example", "sa@p.iam.gserviceaccount.com", "https://ops.example", True),
    ("https://backend.example", "sa@p.iam.gserviceaccount.com", "", True),
    ("https://backend.example", "sa@p.iam.gserviceaccount.com", "not a url", True),
    ("https://backend.example", "sa@p.iam.gserviceaccount.com", "https://backend.example/", False),
    ("https://backend.example", " , ", "https://ops.example", False),
    ("", "sa@p.iam.gserviceaccount.com", "https://ops.example", False),
    ("http://backend.example", "sa@p.iam.gserviceaccount.com", "https://ops.example", False),
    ("https://backend.example/path", "sa@p.iam.gserviceaccount.com", "https://ops.example", False),
    ("https://backend.example:8443", "sa@p.iam.gserviceaccount.com", "https://ops.example", False),
])
def test_the_purchase_channel_is_on_only_with_its_own_audience_and_accounts(monkeypatch, purchase, accounts, ops,
                                                                             want):
    monkeypatch.setenv(oidc.PURCHASE_AUDIENCE_ENV, purchase)
    monkeypatch.setenv(oidc.PURCHASE_SERVICE_ACCOUNTS_ENV, accounts)
    monkeypatch.setenv(oidc.AUDIENCE_ENV, ops)
    assert oidc.purchase_gateway_identity_enabled() is want


def test_the_purchase_verifier_names_its_own_role_and_reads_only_its_own_envs(monkeypatch):
    principal = oidc.verify_purchase_gateway_identity(mint())
    assert principal == {"role": oidc.PURCHASE_GATEWAY_IDENTITY_ROLE, "email": GATEWAY_SA,
                         "auth_method": "gateway_oidc", "audience": AUDIENCE}
    # The ops allow-list does not widen the purchase one, nor the reverse.
    monkeypatch.setenv(oidc.SERVICE_ACCOUNTS_ENV, f"{GATEWAY_SA},{OTHER_SA}")
    with pytest.raises(oidc._Refused):
        oidc.verify_purchase_gateway_identity(mint(email=OTHER_SA))
    with pytest.raises(oidc._Refused):
        oidc.verify_gateway_identity(mint())  # a purchase token is not an ops token
    monkeypatch.delenv(oidc.PURCHASE_AUDIENCE_ENV)
    with pytest.raises(oidc._Refused) as refused:
        oidc.verify_purchase_gateway_identity(mint())
    assert refused.value.code == "purchase_identity_unconfigured"


async def test_identity_the_gateway_token_is_what_lets_the_read_count(client, monkeypatch, door_mounted,
                                                                      gateway_identity):
    """The control for every case above: the same read, the same stale proof, the real token: it buys."""
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) == "amount_over_limit", r.text
    assert len(gateway_identity) == 1  # one certs read, served here


async def test_identity_is_asked_only_for_a_read_that_could_count(client, monkeypatch, door_mounted):
    """An anonymous caller must not be able to make us verify (and fetch certs): off, no read, or no variant -- the
    token is never looked at."""
    asked = []

    async def spy(headers, **_):  # `state=`: the gateway-only dependency's verified identity (none here)
        asked.append(1)
        return True
    monkeypatch.setattr(door_live, "from_gateway", spy)
    await seed(monkeypatch)
    monkeypatch.delenv(FLAG, raising=False)
    await create(client, monkeypatch, door_read=found(), key="ask-off")
    monkeypatch.setenv(FLAG, "1")
    await create(client, monkeypatch, headers={IDH: mint()}, key="ask-no-read")
    await create(client, monkeypatch, door_read=found(), by="variant_key", key="ask-no-variant")
    assert asked == []
    await create(client, monkeypatch, door_read=found(), key="ask-yes")
    assert asked == [1]


async def test_identity_a_verifier_that_hangs_or_breaks_ignores_the_read(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    monkeypatch.setattr(oidc, "VERIFY_TIMEOUT_SECONDS", 0.05)

    def slow(token):
        time.sleep(0.5)
        return {"role": oidc.GATEWAY_IDENTITY_ROLE}
    monkeypatch.setattr(oidc, "verify_purchase_gateway_identity", slow)
    r = await create(client, monkeypatch, door_read=found(), key="hang")
    assert error(r) == "row_variant_unverified", r.text

    def broken(token):
        raise RuntimeError("bug")
    monkeypatch.setattr(oidc, "verify_purchase_gateway_identity", broken)
    r = await create(client, monkeypatch, door_read=found(), key="broken")
    assert error(r) == "row_variant_unverified", r.text


async def test_identity_the_token_is_never_logged(client, monkeypatch, door_mounted, caplog):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    caplog.set_level(logging.DEBUG)
    good, bad = mint(), mint(email=OTHER_SA)
    await create(client, monkeypatch, door_read=found(), key="log-good", identity=good)
    await create(client, monkeypatch, door_read=found(), key="log-bad", identity=bad)
    text = caplog.text
    for token in (good, bad):
        for part in token.split("."):
            assert part not in text
    assert "a2a door_read ignored" in text


@pytest.mark.parametrize("headers,want", [
    ({}, False), ({IDH: ""}, False), ({IDH: "  "}, False), (None, False), (object(), False),
], ids=["none", "empty", "blank", "null-bag", "unreadable-bag"])
async def test_from_gateway_never_raises_and_says_no(headers, want):
    assert await door_live.from_gateway(headers) is want


async def test_from_gateway_says_yes_only_for_the_gateways_token():
    assert await door_live.from_gateway({IDH: mint()}) is True
    assert await door_live.from_gateway({IDH: mint(email=OTHER_SA)}) is False


# ── the rule itself, without a route ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,want", [
    ("lip-ink", "lip-ink"), ("Lip-Ink", "lip-ink"), ("%ED%95%9C%EA%B8%80", "한글"), ("a_b-1", "a_b-1"),
    ("", None), ("-lead", None), ("_lead", None), ("sp ace", None), ("a/b", None), ("a.js", None), ("%ZZ", None),
    ("%FF", None), (None, None), (7, None),
])
def test_handles_compare_in_the_gateways_one_form(raw, want):
    assert door_live.normalize_handle(raw) == want


@pytest.mark.parametrize("url,want", [
    (f"https://{DOMAIN}/products/lip-ink", "lip-ink"),
    (f"https://{DOMAIN}/products/Lip-Ink?variant={VARIANT}#x", "lip-ink"),
    (f"https://{DOMAIN}/collections/all/products/lip-ink", "lip-ink"),
    (f"https://{DOMAIN}/pages/lip-ink", None),
    ("not a url", None),
])
def test_the_seeds_own_page_names_the_product(url, want):
    assert door_live.seed_product_handle({"destination_url": url}) == want
    other = f"https://{DOMAIN}/products/x"
    assert door_live.seed_product_handle({"canonical_url": url, "destination_url": other}) == want


def test_prove_reads_nothing_but_its_arguments():
    now = datetime(2026, 12, 11, 15, 1, tzinfo=timezone.utc)
    read = json.loads(open(os.path.join(FIXTURES, "found.json"), "rb").read())
    proof = door_live.prove(read, merchant_host=DOMAIN, seed={"destination_url": f"https://{DOMAIN}/products/lip-ink"},
                            seed_host=DOMAIN, variant_id=VARIANT, market_country="US", market_currency="USD", now=now)
    assert proof == door_live.DoorLiveProof(VARIANT, 1399, "USD", now - timedelta(minutes=1))
    with pytest.raises(svc.PurchaseRefused) as refused:
        door_live.prove(read, merchant_host=DOMAIN, seed={"destination_url": f"https://{DOMAIN}/products/lip-ink"},
                        seed_host=None, variant_id=VARIANT, market_country="US", market_currency="USD", now=now)
    assert refused.value.reason == "row_variant_unverified"


# ── a product whose only sku is the placeholder: the stored proof names the variant, the door must agree ──

async def placeholder_only():
    """The fixture's one sku turned into the `::canonical` placeholder (it names no variant): only the stored proof
    can say which variant the cart buys. Its offer stays, now the product-level price."""
    await database.execute("UPDATE catalog_skus SET sku_key = :new, source_variant_id = :pk WHERE sku_key = :old",
                           {"new": PRODUCT + reap._CANONICAL_SKU_SUFFIX, "pk": PRODUCT, "old": SKU})
    await database.execute("UPDATE catalog_offers SET sku_key = :new WHERE sku_key = :old",
                           {"new": PRODUCT + reap._CANONICAL_SKU_SUFFIX, "old": SKU})


async def test_placeholder_only_silence_and_agreement_buy_as_before(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch)
    await placeholder_only()
    assert error(await create(client, monkeypatch, key="ph-silent")) == "amount_over_limit"
    r = await create(client, monkeypatch, door_read=found(), key="ph-found")
    assert error(r) == "amount_over_limit", r.text


@pytest.mark.parametrize("read,code", [
    (lambda: golden("not_found.json"), "row_variant_unverified"),
    (lambda: found(available=False), "row_variant_unverified"),
    (lambda: found(variant_id="40000000000002"), "row_variant_unverified"),
    (lambda: found(product_handle="other-product"), "row_variant_unverified"),
    (lambda: found(price_minor=1400), "row_price_stale"),
], ids=["not-found", "unavailable", "other-variant", "other-product", "other-price"])
async def test_placeholder_only_a_read_that_disagrees_with_the_stored_proof_refuses(client, monkeypatch, door_mounted,
                                                                                    read, code):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch)
    await placeholder_only()
    r = await create(client, monkeypatch, door_read=read())
    assert error(r) == code, r.text


async def test_placeholder_only_a_door_read_never_stands_in_for_a_stale_stored_proof(client, monkeypatch,
                                                                                    door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await placeholder_only()
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) == "row_variant_unverified", r.text


# ── a variant whose own sku has no offer: the placeholder's price, under the existing sole gate, must be the store's ──

async def offer_on_the_placeholder_only(price="13.99"):
    """The mirror's usual shape: the real variant sku carries no offer; the `::canonical` placeholder carries it."""
    placeholder = PRODUCT + reap._CANONICAL_SKU_SUFFIX
    seller = await database.fetch_val("SELECT merchant_id FROM catalog_products WHERE product_key = :pk",
                                      {"pk": PRODUCT})
    await database.execute(
        "INSERT INTO catalog_skus (sku_key,product_key,merchant_id,platform,source_product_id,source_variant_id,title,"
        "currency) VALUES (:sku,:pk,:seller,'external_seed','x',:pk,'Default','USD')",
        {"sku": placeholder, "pk": PRODUCT, "seller": seller})
    await database.execute(
        "UPDATE catalog_offers SET sku_key = :ph, merchant_effective_price = :price WHERE sku_key = :sku",
        {"ph": placeholder, "price": price, "sku": SKU})


async def test_a_placeholder_priced_variant_buys_on_a_door_read_at_the_same_price(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await offer_on_the_placeholder_only()
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) == "amount_over_limit", r.text


async def test_a_placeholder_priced_variant_at_another_price_than_the_store_is_refused(client, monkeypatch,
                                                                                     door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await offer_on_the_placeholder_only()
    r = await create(client, monkeypatch, door_read=found(price_minor=1299))
    assert error(r) == "row_price_stale", r.text


async def test_a_placeholder_never_prices_a_variant_of_a_product_the_stored_proof_says_has_several(client, monkeypatch,
                                                                                                door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await offer_on_the_placeholder_only()
    await database.execute("UPDATE external_product_seeds SET seed_data = replace(seed_data, :a, :b) WHERE id = :id",
                           {"a": '"live_variant_count": 1', "b": '"live_variant_count": 2', "id": SEED})
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) == "row_unpriced", r.text


@pytest.fixture
def live_quote(monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_QUOTE_ENABLED_ENV, "1")


@pytest.mark.parametrize("minor", [1299, 1499])
async def test_live_quote_prices_the_purchase_only_and_replay_keeps_it(
        client, monkeypatch, door_mounted, live_quote, minor):
    await seed(monkeypatch, proof_age_days=STALE)
    await _ledgers_ready()
    args = dict(expected=minor, cap="USD:100000", key=f"quoted-{minor}")
    opened = await create(client, monkeypatch, door_read=found(price_minor=minor), **args)
    assert opened.status_code == 202, opened.text
    purchase = opened.json()["purchase_id"]
    # The same buyer request with a new observation replays the original price.
    again = await create(client, monkeypatch, door_read=found(price_minor=minor + 10), **args)
    assert again.status_code == 202 and again.json()["purchase_id"] == purchase, again.text
    row = await database.fetch_one(
        "SELECT our_price_minor, currency FROM a2a_rail_purchases WHERE id = :id", {"id": purchase})
    assert row["our_price_minor"] == minor and row["currency"] == "USD"
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 1
    original = await database.fetch_val(
        "SELECT merchant_effective_price FROM catalog_offers WHERE sku_key = :sku", {"sku": SKU})
    assert float(original) == 13.99
    changed = await create(client, monkeypatch, door_read=found(), **{**args, "expected": 1399})
    assert error(changed) == "idempotency_conflict", changed.text


@pytest.fixture
def live_only(monkeypatch, live_quote):
    monkeypatch.setenv(door_live.A2A_LIVE_PRICE_REQUIRED_ENV, "1")


def why(response):
    return error(response), response.json().get("verification_reason") or (
        (response.json().get("detail") or {}).get("verification_reason") if isinstance(response.json().get("detail"), dict) else None)


@pytest.mark.parametrize("minor", [1399, 1499], ids=["our-price", "another-price"])
async def test_live_price_required_the_stores_price_sells_whether_or_not_it_is_ours(
        client, monkeypatch, door_mounted, live_only, minor):
    await seed(monkeypatch, proof_age_days=STALE)
    await _ledgers_ready()
    opened = await create(client, monkeypatch, door_read=found(price_minor=minor), expected=minor,
                          cap="USD:100000", key=f"live-only-{minor}")
    assert opened.status_code == 202, opened.text


async def test_live_price_required_a_silent_store_is_try_again_and_never_our_price(
        client, monkeypatch, door_mounted, live_only):
    """Our stored proof and price are fresh and equal to the buyer's: without the store's word they sell nothing."""
    await seed(monkeypatch)
    assert why(await create(client, monkeypatch, key="silent")) == ("row_variant_unverified", "store_timeout")
    # A read nobody vouches for is no word of the store's either.
    forged = await create(client, monkeypatch, door_read=found(), identity=None, key="forged")
    assert why(forged) == ("row_variant_unverified", "store_timeout")
    # Shown another price than ours, the buyer hears the same: never "price changed" on our word.
    other = await create(client, monkeypatch, expected=1499, key="other")
    assert why(other) == ("row_variant_unverified", "store_timeout")


async def test_live_price_required_the_buyer_names_the_option(client, monkeypatch, door_mounted, live_only):
    await seed(monkeypatch)
    r = await create(client, monkeypatch, door_read=found(), by="variant_key")
    assert why(r) == ("row_variant_ambiguous", None), r.text


async def test_live_price_required_a_loader_that_took_no_live_price_sells_nothing(
        client, monkeypatch, door_mounted, live_only):
    await seed(monkeypatch)
    real = reap._load_cart_link_item

    async def imported(**kwargs):  # as the loader of an imported listing: it ignores the read
        facts, *rest = await real(**{k: v for k, v in kwargs.items() if k != "door_read"})
        return (facts, *rest)

    monkeypatch.setattr(reap, "_load_cart_link_item", imported)
    r = await create(client, monkeypatch, door_read=found())
    assert why(r) == ("row_variant_unverified", "checkout_unverified"), r.text


async def test_live_price_required_a_store_the_read_cannot_cover_is_refused_by_name(
        client, monkeypatch, door_mounted, live_only):
    """A WooCommerce store has no such door: "try again" would be a promise nobody can keep."""
    import routes.agent_commerce_woo_cart as woo_cart

    await seed(monkeypatch)
    monkeypatch.setattr(woo_cart, "is_woo_merchant", lambda domain: True)
    r = await create(client, monkeypatch, door_read=found())
    assert why(r) == ("row_variant_unverified", "checkout_unverified"), r.text


@pytest.mark.parametrize("off", [door_live.A2A_DOOR_LIVE_QUOTE_ENABLED_ENV, FLAG, door_live.A2A_LIVE_PRICE_REQUIRED_ENV])
async def test_live_price_required_needs_every_switch_of_its_channel(client, monkeypatch, door_mounted, live_only, off):
    """Alone it would stop every sale: without the channel that brings the store's price it does nothing."""
    monkeypatch.delenv(off)
    assert door_live.price_required() is False
    await seed(monkeypatch)
    assert error(await create(client, monkeypatch)) == "amount_over_limit"


@pytest.mark.parametrize("expected,change,options,reason", [
    (1399, {"price_minor": 1499}, {}, "price_changed"),
    (1399, {"price_minor": 1299}, {}, "price_changed"),
    (1499, {"price_minor": 1499}, {"currency": "CAD"}, "price_changed"),
    (1499, {"price_minor": 1499}, {"quantity": 2, "cap": "USD:2800"}, "amount_over_limit"),
    (1499, {"price_minor": 1499}, {"identity": None}, "row_variant_unverified"),
    (1499, {"price_minor": 1499, "currency": "CAD"}, {}, "row_currency_mismatch"),
    (1499, {"price_minor": 1499, "available": False}, {}, "row_variant_unverified"),
    (1499, {"price_minor": 1499, "product_handle": "other"}, {}, "row_variant_unverified"),
    (1499, {"price_minor": 1499, "variant_id": "40000000000002"}, {}, "row_variant_unverified"),
])
async def test_live_quote_guards_before_click(
        client, monkeypatch, door_mounted, live_quote, expected, change, options, reason):
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, expected=expected, door_read=found(**change), **options)
    assert error(r) == reason, r.text
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


@pytest.mark.parametrize("seconds", [-65, 10])
async def test_live_quote_has_a_tighter_window_than_variant_proof(
        client, monkeypatch, door_mounted, live_quote, seconds):
    await seed(monkeypatch)
    read = found(price_minor=1299, read_at=_at(timedelta(seconds=seconds)))
    r = await create(client, monkeypatch, expected=1299, door_read=read)
    assert error(r) == "row_price_stale", r.text
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


@pytest.mark.parametrize("case,reason", [
    ("placeholder", "row_price_stale"), ("no-offer", "row_unpriced"), ("silent", "price_changed"),
    ("no-identity", "price_changed"), ("proof-off", "price_changed"), ("quote-off", "row_price_stale"),
])
async def test_live_quote_cannot_bypass_offer_or_trust_checks(
        client, monkeypatch, door_mounted, live_quote, case, reason):
    await seed(monkeypatch)
    if case == "placeholder":
        await offer_on_the_placeholder_only()
    elif case == "no-offer":
        await database.execute("DELETE FROM catalog_offers WHERE sku_key = :sku", {"sku": SKU})
    elif case == "proof-off":
        monkeypatch.setenv(FLAG, "0")
    elif case == "quote-off":
        monkeypatch.setenv(door_live.A2A_DOOR_LIVE_QUOTE_ENABLED_ENV, "0")
    r = await create(client, monkeypatch, expected=1299, identity=None if case == "no-identity" else _GATEWAY,
                     door_read=None if case == "silent" else found(price_minor=1299))
    assert error(r) == reason, r.text
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


# ── a product selection's check (routes/agent_product_selections.py: eligibility and quote) ─────────────────────
# The picker's server reads the same door and hands the same block to `_checked_cart_selection`, which hands it to the
# SAME loader: the real catalog, seed and offer reads, the real rule. The route's own gate (the flag, the internal key)
# is tests/test_agent_product_selections_door_read.py's.


class _AnyMerchant:
    def can_access_merchant(self, seller):
        return True


async def _selection_check(door_read=None):
    return await reap._checked_cart_selection(
        context=_AnyMerchant(), merchant_host=DOMAIN, market="US", product_key=PRODUCT, variant_id=VARIANT,
        market_currency="USD", **({"door_read": door_read} if door_read is not None else {}))


async def test_selection_a_found_read_proves_the_pick_the_stale_stored_proof_could_not(monkeypatch):
    await seed(monkeypatch, proof_age_days=STALE)
    with pytest.raises(svc.PurchaseRefused) as refused:
        await _selection_check()
    assert refused.value.reason == "row_variant_unverified"
    facts, resolved, sku = await _selection_check(found())
    assert (resolved, sku, facts["our_price_minor"], facts["currency"]) == (VARIANT, SKU, 1399, "USD")
    assert "door_quote" not in facts  # the store's price is the offer's: nothing to quote


async def test_selection_a_live_negative_refuses_even_a_fresh_stored_proof(monkeypatch):
    await seed(monkeypatch)
    await _selection_check()  # the fresh stored proof alone sells it
    with pytest.raises(svc.PurchaseRefused) as refused:
        await _selection_check(golden("not_found.json"))
    assert refused.value.reason == "row_variant_unverified"


@pytest.mark.parametrize("change", [{"variant_id": "1234567"}, {"available": False}, {"host": "other.example"}],
                         ids=["another-variant", "unavailable", "another-host"])
async def test_selection_a_read_that_is_not_about_this_pick_is_refused(monkeypatch, change):
    await seed(monkeypatch, proof_age_days=STALE)
    with pytest.raises(svc.PurchaseRefused) as refused:
        await _selection_check(found(**change))
    assert refused.value.reason == "row_variant_unverified"


async def test_selection_a_store_price_other_than_the_offer_is_quoted_only_with_the_quote_switch(monkeypatch):
    await seed(monkeypatch, proof_age_days=STALE)
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_QUOTE_ENABLED_ENV, "0")
    with pytest.raises(svc.PurchaseRefused) as refused:
        await _selection_check(found(price_minor=1299))
    assert refused.value.reason == "row_price_stale"
    monkeypatch.setenv(door_live.A2A_DOOR_LIVE_QUOTE_ENABLED_ENV, "1")
    facts, _resolved, _sku = await _selection_check(found(price_minor=1299))
    assert facts["our_price_minor"] == 1399 and facts["door_quote"].quoted_unit_minor() == 1299


# ── sole-variant placeholder live quotes (A2A_DOOR_LIVE_QUOTE_SOLE_PLACEHOLDER_ENABLED, default off) ──────────

SOLE_PH_FLAG = door_live.A2A_DOOR_LIVE_QUOTE_SOLE_PLACEHOLDER_ENABLED_ENV
RAILS_QUOTE_FLAG = door_live.PURCHASE_DOOR_LIVE_QUOTE_RAILS_ENABLED_ENV


@pytest.fixture
def sole_ph_quote(monkeypatch, live_quote):
    monkeypatch.setenv(SOLE_PH_FLAG, "1")


@pytest.mark.parametrize("off", [FLAG, door_live.A2A_DOOR_LIVE_QUOTE_ENABLED_ENV, SOLE_PH_FLAG])
def test_sole_placeholder_quote_needs_all_three_switches(monkeypatch, sole_ph_quote, off):
    assert door_live.sole_placeholder_quote_enabled() is True
    monkeypatch.delenv(off, raising=False)
    assert door_live.sole_placeholder_quote_enabled() is False


@pytest.mark.parametrize("minor", [1299, 1499])
async def test_sole_placeholder_quote_off_still_refuses_differing_price(
        client, monkeypatch, door_mounted, live_quote, minor):
    monkeypatch.delenv(SOLE_PH_FLAG, raising=False)
    await seed(monkeypatch)
    await placeholder_only()
    r = await create(client, monkeypatch, door_read=found(price_minor=minor), expected=minor,
                     cap="USD:100000", key=f"sole-ph-off-{minor}")
    assert error(r) == "row_price_stale", r.text
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


@pytest.mark.parametrize("minor", [1299, 1499])
async def test_sole_placeholder_quote_on_prices_the_purchase_without_updating_catalog(
        client, monkeypatch, door_mounted, sole_ph_quote, minor):
    await seed(monkeypatch)
    await placeholder_only()
    await _ledgers_ready()
    args = dict(expected=minor, cap="USD:100000", key=f"sole-ph-on-{minor}")
    opened = await create(client, monkeypatch, door_read=found(price_minor=minor), **args)
    assert opened.status_code == 202, opened.text
    purchase = opened.json()["purchase_id"]
    again = await create(client, monkeypatch, door_read=found(price_minor=minor + 10), **args)
    assert again.status_code == 202 and again.json()["purchase_id"] == purchase, again.text
    row = await database.fetch_one(
        "SELECT our_price_minor, currency FROM a2a_rail_purchases WHERE id = :id", {"id": purchase})
    assert row["our_price_minor"] == minor and row["currency"] == "USD"
    ctx_raw = await database.fetch_val("SELECT context FROM surface_click_events LIMIT 1")
    ctx = json.loads(ctx_raw) if isinstance(ctx_raw, str) else dict(ctx_raw)
    assert ctx["price_source"] == "door_live"
    assert ctx["catalog_unit_minor"] == 1399 and ctx["quoted_unit_minor"] == minor
    original = await database.fetch_val(
        "SELECT merchant_effective_price FROM catalog_offers WHERE sku_key = :sku",
        {"sku": PRODUCT + reap._CANONICAL_SKU_SUFFIX})
    assert float(original) == 13.99


@pytest.mark.parametrize("expected,change,options,reason", [
    (1399, {"price_minor": 1499}, {}, "price_changed"),
    (1499, {"price_minor": 1499, "read_at": lambda: _at(timedelta(seconds=-65))}, {}, "row_price_stale"),
    (1499, {"price_minor": 1499, "currency": "CAD"}, {}, "row_currency_mismatch"),
    (1499, {"price_minor": 1499}, {"identity": None}, "price_changed"),
    (1499, {"price_minor": 1499}, {"quantity": 2, "cap": "USD:2800"}, "amount_over_limit"),
], ids=["expected-mismatch", "quote-expired", "currency-mismatch", "no-identity", "cap-on-live-total"])
async def test_sole_placeholder_quote_guards_fail_closed_before_click(
        client, monkeypatch, door_mounted, sole_ph_quote, expected, change, options, reason):
    await seed(monkeypatch)
    await placeholder_only()
    patch = {k: (v() if callable(v) else v) for k, v in change.items()}
    r = await create(client, monkeypatch, expected=expected, door_read=found(**patch), **options)
    assert error(r) == reason, r.text
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


async def test_sole_placeholder_quote_never_accepts_stale_sole_proof(
        client, monkeypatch, door_mounted, sole_ph_quote):
    await seed(monkeypatch, proof_age_days=STALE)
    await placeholder_only()
    r = await create(client, monkeypatch, expected=1499, door_read=found(price_minor=1499), key="sole-stale")
    assert error(r) == "row_variant_unverified", r.text


async def test_sole_placeholder_quote_never_accepts_door_live_scope_with_stale_proof(
        client, monkeypatch, door_mounted, sole_ph_quote):
    await seed(monkeypatch, proof_age_days=STALE)
    await offer_on_the_placeholder_only()
    r = await create(client, monkeypatch, expected=1499, door_read=found(price_minor=1499), key="ph-door-live-stale")
    assert error(r) == "row_price_stale", r.text


async def test_sole_placeholder_quote_never_accepts_multi_variant_named_proof(
        client, monkeypatch, door_mounted, sole_ph_quote):
    await seed(monkeypatch)
    raw = await database.fetch_val("SELECT seed_data FROM external_product_seeds WHERE id = :id", {"id": SEED})
    data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    data["snapshot"]["shopify_cart_proof"].update({"scope": "named_variant", "live_variant_count": 2})
    await database.execute("UPDATE external_product_seeds SET seed_data = :d WHERE id = :id",
                           {"d": json.dumps(data), "id": SEED})
    await placeholder_only()
    r = await create(client, monkeypatch, expected=1499, door_read=found(price_minor=1499), key="ph-named-multi")
    assert error(r) == "row_variant_unverified", r.text


async def test_sole_placeholder_quote_multi_variant_offer_on_placeholder_is_row_unpriced(
        client, monkeypatch, door_mounted, sole_ph_quote):
    await seed(monkeypatch)
    raw = await database.fetch_val("SELECT seed_data FROM external_product_seeds WHERE id = :id", {"id": SEED})
    data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    data["snapshot"]["shopify_cart_proof"].update({"scope": "named_variant", "live_variant_count": 2})
    await database.execute("UPDATE external_product_seeds SET seed_data = :d WHERE id = :id",
                           {"d": json.dumps(data), "id": SEED})
    await offer_on_the_placeholder_only()
    r = await create(client, monkeypatch, expected=1499, door_read=found(price_minor=1499), key="ph-named-offer")
    assert error(r) == "row_unpriced", r.text


# ── Reap create & resume gateway `door_read` pass-through (PURCHASE_DOOR_LIVE_QUOTE_RAILS_ENABLED, off) ──────

@pytest.fixture
def rails_quote(monkeypatch, live_quote):
    monkeypatch.setenv(RAILS_QUOTE_FLAG, "1")


@pytest.mark.parametrize("off", [FLAG, door_live.A2A_DOOR_LIVE_QUOTE_ENABLED_ENV, RAILS_QUOTE_FLAG])
def test_rails_quote_needs_all_three_switches(monkeypatch, rails_quote, off):
    assert door_live.rails_quote_enabled() is True
    monkeypatch.delenv(off, raising=False)
    assert door_live.rails_quote_enabled() is False


async def _reap_create(client, *, door_read=None, identity=_GATEWAY, key="reap-door-live",
                       expected=1399, currency="USD", quantity=1):
    selected = dict(await witness(client), unit_price_minor=expected, currency=currency, quantity=quantity)
    request = create_body(selected, key, by="variant_id")
    headers = {}
    if door_read is not None:
        request["door_read"] = door_read
        if identity is _GATEWAY:
            headers[IDH] = mint()
        elif identity is not None:
            headers[IDH] = identity
    return await client.post("/agent/v2/commerce/reap/purchases", json=request, headers=headers), request


async def test_reap_create_ignores_door_read_when_rails_quote_switch_is_off(client, monkeypatch, live_quote):
    monkeypatch.delenv(RAILS_QUOTE_FLAG, raising=False)
    await seed(monkeypatch, proof_age_days=STALE)
    called = []
    monkeypatch.setattr(door_live, "prove", lambda *a, **k: called.append(1))
    r, _ = await _reap_create(client, door_read=found(price_minor=1499), expected=1499, key="reap-off")
    assert error(r) == "row_variant_unverified", r.text
    assert called == []


@pytest.mark.parametrize("minor", [1299, 1399, 1499])
async def test_reap_create_passes_verified_door_read_and_strips_internal_keys(
        client, monkeypatch, rails_quote, minor):
    await seed(monkeypatch, proof_age_days=STALE)
    r, req = await _reap_create(client, door_read=found(price_minor=minor), expected=minor, key=f"reap-live-{minor}")
    assert r.status_code == 202, r.text
    purchase_id = r.json()["purchase_id"]
    row = await database.fetch_one(
        "SELECT our_price_minor, currency FROM reap_agentic_purchases WHERE id = :id", {"id": purchase_id})
    assert row["our_price_minor"] == minor and row["currency"] == "USD"
    # Retry with a newer observation (even a different price) replays the original purchase.
    again, _ = await _reap_create(client, door_read=found(price_minor=minor + 25), expected=minor,
                                  key=f"reap-live-{minor}")
    assert again.status_code == 202 and again.json()["purchase_id"] == purchase_id, again.text
    # Catalog offer stays untouched at 13.99.
    original = await database.fetch_val(
        "SELECT merchant_effective_price FROM catalog_offers WHERE sku_key = :sku", {"sku": SKU})
    assert float(original) == 13.99
    ctx_raw = await database.fetch_val("SELECT context FROM surface_click_events LIMIT 1")
    ctx = json.loads(ctx_raw) if isinstance(ctx_raw, str) else dict(ctx_raw)
    if minor != 1399:
        assert ctx["price_source"] == "door_live"
        assert ctx["catalog_unit_minor"] == 1399 and ctx["quoted_unit_minor"] == minor
    else:
        assert "price_source" not in ctx
    assert req["expected_unit_price_minor"] == minor


async def test_reap_create_door_read_guards_fail_closed(client, monkeypatch, rails_quote, prepare_auth_agent):
    await seed(monkeypatch)
    # Expected price mismatch refuses price_changed.
    r, _ = await _reap_create(client, door_read=found(price_minor=1499), expected=1399, key="reap-mismatch")
    assert error(r) == "price_changed", r.text
    # Unauthenticated read is ignored (falls back to stored price -> price_changed on 1499).
    r, _ = await _reap_create(client, door_read=found(price_minor=1499), identity=None, expected=1499, key="reap-unauth")
    assert error(r) == "price_changed", r.text
    # Expired 60s quote refuses row_price_stale.
    r, _ = await _reap_create(client, door_read=found(price_minor=1499, read_at=_at(timedelta(seconds=-65))),
                              expected=1499, key="reap-expired")
    assert error(r) == "row_price_stale", r.text
    # Pilot scope cap enforces live quoted total, not stored catalog total.
    monkeypatch.setenv("REAP_AGENTIC_PILOT_SCOPE", json.dumps({
        "agent_ids": [prepare_auth_agent], "merchant_domains": [DOMAIN], "markets": ["US"],
        "product_keys": [PRODUCT], "quantities": [1], "variant_keys": ["shopify:" + VARIANT],
        "currency": "USD", "max_total_minor": 1400,
    }))
    r, _ = await _reap_create(client, door_read=found(price_minor=1499), expected=1499, key="reap-cap")
    assert r.status_code == 404 and error(r) == "not_available_on_this_rail", r.text
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


async def test_reap_handoff_from_unified_door_passes_verified_door_read(
        client, monkeypatch, door_mounted, rails_quote):
    from services.payment_orchestration import router as rail_router

    await seed(monkeypatch, proof_age_days=STALE)
    monkeypatch.setenv("PAYMENT_ORCHESTRATOR_ENABLED", "1")
    monkeypatch.setenv("AGENT_PURCHASE_LEDGER_ENABLED", "1")
    monkeypatch.setattr(rail_router, "choose_rail", lambda **kwargs: rail_router.RailChoice(
        rail="reap", basis="orchestrator_selected_rail"))
    selected = dict(await witness(client), unit_price_minor=1499, currency="USD", quantity=1)
    request = create_body(selected, "reap-handoff-live", by="variant_id")
    request["door_read"] = found(price_minor=1499)
    r = await client.post(DOOR, json=request, headers={IDH: mint()})
    assert r.status_code == 202, r.text
    purchase_id = r.json()["purchase_id"]
    assert purchase_id.startswith("rp_")
    assert await database.fetch_val(
        "SELECT our_price_minor FROM reap_agentic_purchases WHERE id = :id", {"id": purchase_id}) == 1499


async def test_reap_resume_verifies_live_door_read_without_mutating_bound_price(client, monkeypatch, rails_quote):
    import db.reap_agentic_ledger as reap_ledger

    await seed(monkeypatch)
    opened, req = await _reap_create(client, door_read=found(price_minor=1499), expected=1499, key="reap-resume-live")
    assert opened.status_code == 202, opened.text
    pid = opened.json()["purchase_id"]
    await database.execute(
        "UPDATE reap_agentic_purchases SET created_at = :t WHERE id = :id",
        {"t": datetime.now(timezone.utc) - timedelta(seconds=1000), "id": pid},
    )
    assert await reap_ledger.scrub_reconciling_purchase_pii() == [pid]

    # Without door_read, stale stored price (1399) != bound 1499 refuses price_changed.
    no_read = {k: v for k, v in req.items() if k != "door_read"}
    r = await client.post(f"/agent/v2/commerce/reap/purchases/{pid}/resume", json=no_read)
    assert error(r) == "price_changed", r.text

    # Unauthenticated read is ignored -> price_changed.
    r = await client.post(f"/agent/v2/commerce/reap/purchases/{pid}/resume", json={**no_read, "door_read": found(price_minor=1499)})
    assert error(r) == "price_changed", r.text

    # Store price moved away from bound 1499 -> price_changed; bound price untouched.
    r = await client.post(
        f"/agent/v2/commerce/reap/purchases/{pid}/resume",
        json={**no_read, "door_read": found(price_minor=1599)},
        headers={IDH: mint()},
    )
    assert error(r) == "price_changed", r.text
    assert await database.fetch_val("SELECT our_price_minor FROM reap_agentic_purchases WHERE id = :id", {"id": pid}) == 1499

    # Switch off ignores door_read -> price_changed.
    monkeypatch.delenv(RAILS_QUOTE_FLAG, raising=False)
    r = await client.post(
        f"/agent/v2/commerce/reap/purchases/{pid}/resume",
        json={**no_read, "door_read": found(price_minor=1499)},
        headers={IDH: mint()},
    )
    assert error(r) == "price_changed", r.text

    # Switch on + verified gateway door_read matching bound 1499 succeeds without mutating bound price or catalog.
    monkeypatch.setenv(RAILS_QUOTE_FLAG, "1")
    r = await client.post(
        f"/agent/v2/commerce/reap/purchases/{pid}/resume",
        json={**no_read, "door_read": found(price_minor=1499)},
        headers={IDH: mint()},
    )
    assert r.status_code == 200 and r.json()["contact_reentry_required"] is False, r.text
    assert await database.fetch_val("SELECT our_price_minor FROM reap_agentic_purchases WHERE id = :id", {"id": pid}) == 1499
    original = await database.fetch_val(
        "SELECT merchant_effective_price FROM catalog_offers WHERE sku_key = :sku", {"sku": SKU})
    assert float(original) == 13.99
