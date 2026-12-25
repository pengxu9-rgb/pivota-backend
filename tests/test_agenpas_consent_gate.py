"""The AgenPas consent gate (AGENPAS_CONSENT_GATE) on every surface that hands out a rail's hosted URL.

On SQLite, over the REAL app. Only the agent auth dependencies are overridden. No route here may reach the
network. The same fixture purchases (both rails, every state that matters) are read through:

  door      GET /agent/v2/commerce/purchases/{id} and the list
  reap      GET /agent/v2/commerce/reap/purchases/{id} and the list (create / resume / recover answer with
            the same `_owner_view` / `_owner_public_body`)
  internal  GET /agent/internal/commerce/purchases/{id} (the AgenPas read)
  events    the purchase.* webhook payloads services/payment_orchestration/purchase_events.detect writes

GOLDENS. tests/golden/agenpas_consent_gate_off.json holds every surface's bytes as origin/main
(2eee95cf8) answered them, RECORDED BEFORE THIS CHANGE TOUCHED ANY SOURCE (AGENPAS_GOLDEN_RECORD=1
writes it). With every new flag off the branch must answer the same bytes. Only random ids are replaced by
stable names before the comparison; nothing else is normalised. Re-record only on a commit whose old bodies
you can show, never to make a red run green. Re-recorded when the Reap lane's `poll_after_seconds` became
AGENT_POLL_SECONDS (60, 30, 15 -> 5 or 15): with those numbers masked, all 36 old bodies are the new ones.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
from db.schema_guard import ensure_required_schema_light  # noqa: E402
from db.buyer_vault import hash_agent_user_ref  # noqa: E402
import db.a2a_rail_ledger as a2a_ledger  # noqa: E402
import db.agent_purchase_consents as consents_db  # noqa: E402
import db.agent_purchase_ledger as purchases  # noqa: E402
import db.reap_agentic_ledger as reap_ledger  # noqa: E402
import routes.agent_internal_commerce_purchases as internal_routes  # noqa: E402
from routes.agent_auth import get_agent_context  # noqa: E402
from routes.agent_user_auth import AgentUserContext, get_agent_user_context  # noqa: E402
from services.payment_orchestration import purchase_consent, purchase_events  # noqa: E402

from main import app  # noqa: E402

_REAL_ASYNC_CLIENT = httpx.AsyncClient

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; tests/test_agenpas_consent_gate_postgres.py is Postgres")

_REPO = Path(__file__).resolve().parents[1]
GOLDEN_OFF = _REPO / "tests/golden/agenpas_consent_gate_off.json"
_MOUNTED_AT_IMPORT = any(getattr(r, "path", "").startswith("/agent/internal/commerce/purchases") for r in app.routes)
_WRITE_MOUNTED_AT_IMPORT = any(getattr(r, "path", "").endswith("/consents") for r in app.routes)

DOOR = "/agent/v2/commerce/purchases"
REAP = "/agent/v2/commerce/reap/purchases"
INTERNAL = "/agent/internal/commerce/purchases"
READ_KEY = "agenpas_read_test_key_0123456789abcdef"
AGENT = "agent_consent_gate"
USER_REF = "user-consent-gate"


def _owner() -> str:
    """The owner hash AT CALL TIME: it is keyed by env (BUYER_IDENTITY_LINK_SECRET and its fallbacks), which
    other test files set and unset, so a hash taken at import can differ from what the route computes."""
    return hash_agent_user_ref(USER_REF)

EMAIL = "buyer@example.test"
STREET = "1 Placeholder Way"
A2A_HOST = "pay.rail.example"
FIXED = "2026-11-01 00:00:00"
FUTURE = "2999-01-01 00:00:00"

#: Every hosted URL a fixture purchase carries. A gated body must contain none of them, anywhere.
URLS = {
    "R_enroll": "https://pay.prava.space/enroll/golden1",
    "R_approve": "https://pay.prava.space/approve/golden1",
    "A_bind": f"https://{A2A_HOST}/bind/golden1",
    "A_approve": f"https://{A2A_HOST}/approve/golden1",
    "A_3ds": f"https://{A2A_HOST}/3ds/golden1",
}


@pytest.fixture(autouse=True)
async def _db():
    if not database.is_connected:
        await database.connect()
    for table in ("agent_purchase_events", "agent_purchases", "reap_agentic_purchases", "reap_agentic_enrollments",
                  "a2a_rail_purchases", "a2a_rail_buyer_refs", "agent_purchase_consents"):
        await database.execute(f"DROP TABLE IF EXISTS {table}")
    await ensure_required_schema_light()
    yield


@pytest.fixture(autouse=True)
def _mounted(request):
    """The internal read as an app built with its dial ON registers it (see its own tests). Tests named
    `..._dial_off_at_build_...` see main.app exactly as it was built (dials off in CI)."""
    if "_dial_off_at_build_" in request.node.name or (_MOUNTED_AT_IMPORT and _WRITE_MOUNTED_AT_IMPORT):
        yield
        return
    before = list(app.router.routes)
    app.include_router(internal_routes.router)
    # The consent write as an app built with ITS dial on registers it; its own dial still answers per request.
    app.include_router(internal_routes.consent_router)
    was_mounted = purchase_consent._WRITE_MOUNTED
    purchase_consent.record_write_mount(True)  # what `mount` records when it includes the write
    added = [r for r in app.router.routes if r not in before]
    app.router.routes[:] = added + before
    app.openapi_schema = None
    try:
        yield
    finally:
        app.router.routes[:] = before
        purchase_consent._WRITE_MOUNTED = was_mounted
        app.openapi_schema = None


#: Every new flag this change adds. Off (unset) unless a test sets one.
NEW_FLAGS = (
    "AGENPAS_CONSENT_GATE", "AGENPAS_CONSENT_WRITE_ENABLED", "AGENPAS_TERMS_URL", "AGENPAS_TERMS_VERSION",
    "AGENPAS_PRIVACY_URL", "AGENPAS_PRIVACY_VERSION", "AGENPAS_CONSENT_OFFER_SECRET",
    "AGENPAS_CONSENT_MIN_DWELL_SECONDS", "AGENPAS_INTERNAL_CONSENT_KEY", "A2A_SHIPPING_CAPTURE_ENABLED",
)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in NEW_FLAGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "1")
    monkeypatch.setenv(internal_routes.AGENPAS_INTERNAL_READ_ENABLED_ENV, "1")
    monkeypatch.setenv(internal_routes.INTERNAL_KEY_ENV, READ_KEY)
    monkeypatch.setenv(purchase_events.AGENT_PURCHASE_WEBHOOKS_ENABLED_ENV, "1")
    # The Reap rail live (fake, test-only values) so its list answers; nothing here calls it.
    monkeypatch.setenv("REAP_AGENTIC_ENABLED", "1")
    monkeypatch.setenv("REAP_API_BASE_URL", "https://sandbox.api.reap.global")
    monkeypatch.setenv("REAP_API_KEY", "sk_test_key")
    monkeypatch.setenv("A2A_RAIL_HOSTED_HOST_SHA256", hashlib.sha256(A2A_HOST.encode()).hexdigest())


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    class _NetworkForbidden:
        def __init__(self, *a, **k):
            raise AssertionError("a read reached the network")

    monkeypatch.setattr(httpx, "AsyncClient", _NetworkForbidden, raising=True)


class _Caller:
    agent_id = AGENT
    agent_user_ref: Optional[str] = USER_REF
    agent_name = "Consent gate test"
    allowed_merchants = None
    session_id = "session_consent_gate"

    def can_access_merchant(self, merchant_id: str) -> bool:
        return True


async def _request(method: str, url: str, *, agent: bool = True, **kwargs) -> httpx.Response:
    if agent:
        async def _agent():
            return _Caller()

        app.dependency_overrides[get_agent_context] = _agent
        app.dependency_overrides[get_agent_user_context] = lambda: AgentUserContext(agent_user_ref=USER_REF)
    try:
        transport = httpx.ASGITransport(app=app)
        async with _REAL_ASYNC_CLIENT(transport=transport, base_url="http://test") as http:
            return await http.request(method, url, **kwargs)
    finally:
        app.dependency_overrides.pop(get_agent_context, None)
        app.dependency_overrides.pop(get_agent_user_context, None)


async def _internal(purchase_id: str) -> httpx.Response:
    return await _request("GET", f"{INTERNAL}/{purchase_id}", agent=False,
                          headers={"X-Internal-Key": READ_KEY, "X-Agenpas-Agent-Id": AGENT})


async def _fix_timestamps(table: str, row_id: str, keep: tuple) -> None:
    """Every timestamp a fixture row holds, set to one fixed instant, so the bodies are the same bytes on
    every run. `state_entered_at` stays live (the events job's lookback reads it); `keep` are set by hand."""
    columns = [r["name"] for r in await database.fetch_all(f"SELECT name FROM pragma_table_info('{table}')")]
    row = dict(await database.fetch_one(f"SELECT * FROM {table} WHERE id = :i", {"i": row_id}))
    fixed = [c for c in columns if c.endswith("_at") and row.get(c) is not None
             and c not in keep and c not in ("state_entered_at", "next_poll_at")]
    if fixed:
        assignments = ", ".join(f"{c} = :fixed" for c in fixed)
        await database.execute(f"UPDATE {table} SET {assignments} WHERE id = :i", {"i": row_id, "fixed": FIXED})


async def _reap(name: str, state: str, **columns: Any) -> str:
    purchase = await reap_ledger.create_purchase(
        buyer_ref="bref_consent_gate", agent_id=AGENT, agent_user_ref_hash=_owner(),
        merchant_domain="merchant.example", product_key="pk_1", product_name="Placeholder Serum", quantity=1,
        currency="USD", our_price_minor=4250, buyer_email=EMAIL,
        shipping_address={"addressLine1": STREET, "city": "Placeholder City"},
    )
    rp = purchase["id"]
    updates = {"state": state, **columns}
    assignments = ", ".join(f"{k} = :{k}" for k in updates)
    await database.execute(f"UPDATE reap_agentic_purchases SET {assignments} WHERE id = :id", {**updates, "id": rp})
    await _fix_timestamps("reap_agentic_purchases", rp, keep=tuple(k for k in columns if k.endswith("_at")))
    return rp


async def _a2a(state: str, **columns: Any) -> str:
    row = await a2a_ledger.create_purchase(
        agent_id=AGENT, agent_user_ref_hash=_owner(), merchant_domain="merchant.example",
        checkout_url="https://merchant.example/cart/40000000001:1", currency="USD", our_price_minor=4650,
        buyer_email=EMAIL, shipping_address={"addressLine1": STREET, "city": "Placeholder City"})
    updates = {"state": state, **columns}
    assignments = ", ".join(f"{k} = :{k}" for k in updates)
    await database.execute(f"UPDATE a2a_rail_purchases SET {assignments} WHERE id = :id", {**updates, "id": row["id"]})
    await _fix_timestamps("a2a_rail_purchases", row["id"], keep=tuple(k for k in columns if k.endswith("_at")))
    return row["id"]


async def _fixtures() -> Dict[str, str]:
    """name -> rail purchase id. Every state of both rails a hosted URL can ride on, and their neighbours."""
    ids: Dict[str, str] = {}
    ids["R_resolving"] = await _reap("R_resolving", "resolving")
    ids["R_enroll"] = await _reap("R_enroll", "needs_enrollment")
    await database.execute(
        "INSERT INTO reap_agentic_enrollments (id, buyer_ref, agent_id, status, hosted_url, hosted_url_expires_at, "
        "created_at, updated_at) VALUES ('re_consent_gate_1', 'bref_consent_gate', :a, 'pending', :u, :f, :c, :c)",
        {"a": AGENT, "u": URLS["R_enroll"], "f": FUTURE, "c": FIXED})
    await database.execute(
        "UPDATE reap_agentic_purchases SET enrollment_id = 're_consent_gate_1', hosted_url = :u, "
        "hosted_url_expires_at = :f WHERE id = :i", {"u": URLS["R_enroll"], "f": FUTURE, "i": ids["R_enroll"]})
    ids["R_quoting"] = await _reap("R_quoting", "quoting", quoted_total_minor=4650)
    ids["R_approve"] = await _reap("R_approve", "awaiting_approval", hosted_url=URLS["R_approve"],
                                   hosted_url_expires_at=FUTURE, reap_quote_expires_at=FUTURE, quoted_total_minor=4650)
    ids["R_processing"] = await _reap("R_processing", "processing", quoted_total_minor=4650)
    ids["R_completed"] = await _reap("R_completed", "completed", reap_order_id="ord_merchant_1",
                                     final_total_minor=4650)
    ids["A_bind"] = await _a2a("needs_payment_method", buyer_action_kind="card_binding",
                               buyer_action_url=URLS["A_bind"], buyer_action_expires_at=FUTURE)
    ids["A_quoting"] = await _a2a("quoting")
    ids["A_approve"] = await _a2a("awaiting_authorization", quoted_total_minor=6348, ceiling_source="allowance_v1",
                                  buyer_action_kind="approval", buyer_action_url=URLS["A_approve"],
                                  buyer_action_expires_at=FUTURE)
    ids["A_3ds"] = await _a2a("paying", quoted_total_minor=6348, buyer_action_kind="authenticate",
                              buyer_action_url=URLS["A_3ds"], buyer_action_expires_at=FUTURE)
    ids["A_completed"] = await _a2a("completed", quoted_total_minor=6348, final_total_minor=6348,
                                    merchant_order_id="mord_1")
    for name, rail_id in ids.items():
        if rail_id.startswith("rp_"):
            await purchases.ensure_reap_parent(rail_id, basis="backfill")
        else:
            await purchases.ensure_a2a_parent(rail_id, basis="backfill")
    # Distinct, fixed creation instants: the lists are newest first.
    for n, rail_id in enumerate(ids.values()):
        stamp = f"2026-11-01 00:{n:02d}:00"
        await database.execute("UPDATE agent_purchases SET created_at = :c WHERE rail_purchase_id = :i",
                               {"c": stamp, "i": rail_id})
        table = "reap_agentic_purchases" if rail_id.startswith("rp_") else "a2a_rail_purchases"
        await database.execute(f"UPDATE {table} SET created_at = :c WHERE id = :i", {"c": stamp, "i": rail_id})
    return ids


async def _names(ids: Dict[str, str]) -> Dict[str, str]:
    """Random id -> stable name, for both the rail id and its parent's pp_ id."""
    names = {rail_id: f"<{name}>" for name, rail_id in ids.items()}
    for row in await database.fetch_all("SELECT id, rail_purchase_id FROM agent_purchases"):
        names[row["id"]] = names[row["rail_purchase_id"]].replace("<", "<pp:")
    return names


def _stable(text: str, names: Dict[str, str]) -> str:
    for raw, name in sorted(names.items(), key=lambda kv: -len(kv[0])):
        text = text.replace(raw, name)
    return text


async def _surfaces(ids: Dict[str, str]) -> Dict[str, str]:
    """surface name -> "<status> <body bytes>", ids replaced by their stable names."""
    out: Dict[str, str] = {}
    for name, rail_id in ids.items():
        door = await _request("GET", f"{DOOR}/{rail_id}")
        out[f"door:{name}"] = f"{door.status_code} {door.text}"
        internal = await _internal(rail_id)
        out[f"internal:{name}"] = f"{internal.status_code} {internal.text}"
        if rail_id.startswith("rp_"):
            reap = await _request("GET", f"{REAP}/{rail_id}")
            out[f"reap:{name}"] = f"{reap.status_code} {reap.text}"
    door_list = await _request("GET", f"{DOOR}?limit=50")
    out["door:list"] = f"{door_list.status_code} {door_list.text}"
    reap_list = await _request("GET", f"{REAP}?limit=50")
    out["reap:list"] = f"{reap_list.status_code} {reap_list.text}"
    await purchase_events.detect()
    rows = await database.fetch_all(
        "SELECT e.rail_state, e.event_type, e.status, e.skip_reason, e.payload, p.rail_purchase_id "
        "FROM agent_purchase_events e JOIN agent_purchases p ON p.id = e.purchase_id ORDER BY p.rail_purchase_id")
    by_id = {rail_id: name for name, rail_id in ids.items()}
    for row in rows:
        name = by_id[row["rail_purchase_id"]]
        out[f"event:{name}"] = (f"{row['event_type']} {row['status']} {row['skip_reason']} {row['rail_state']} "
                                f"{row['payload']}")
    names = await _names(ids)
    return {key: _stable(value, names) for key, value in sorted(out.items())}


async def _record_or_load() -> Dict[str, str]:
    if os.getenv("AGENPAS_GOLDEN_RECORD") == "1":
        surfaces = await _surfaces(await _fixtures())
        GOLDEN_OFF.write_text(json.dumps(surfaces, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        pytest.skip("golden recorded")
    return json.loads(GOLDEN_OFF.read_text(encoding="utf-8"))


# ── flags off: byte-identical to main ────────────────────────────────────────────────────────


async def test_with_every_new_flag_off_every_surface_answers_mains_bytes():
    golden = await _record_or_load()
    surfaces = await _surfaces(await _fixtures())
    assert sorted(surfaces) == sorted(golden)
    for key in golden:
        assert surfaces[key] == golden[key], key


async def test_the_golden_covers_every_surface_and_every_hosted_url():
    golden = json.loads(GOLDEN_OFF.read_text(encoding="utf-8"))
    kinds = {key.split(":", 1)[0] for key in golden}
    assert kinds == {"door", "internal", "reap", "event"}
    text = json.dumps(golden)
    for url in URLS.values():
        assert url in text, url


def test_the_internal_routers_openapi_with_the_write_dial_off_is_mains(monkeypatch):
    """tests/golden/agenpas_internal_read_openapi.json is the schema for an app with the read mounted (main's, plus
    the A2A shipping-address write, the change of the delivery details and the ask for another card page on the same router)."""
    from fastapi import FastAPI

    monkeypatch.delenv(purchase_consent.WRITE_ENABLED_ENV, raising=False)
    fresh = FastAPI()
    assert internal_routes.mount(fresh) is True
    golden = json.loads((_REPO / "tests/golden/agenpas_internal_read_openapi.json").read_text("utf-8"))
    assert fresh.openapi() == golden
    assert not any(getattr(r, "path", "").endswith("/consents") for r in fresh.routes)


def test_mount_registers_the_consent_write_only_with_its_dial_on(monkeypatch):
    from fastapi import FastAPI

    monkeypatch.delenv(internal_routes.AGENPAS_INTERNAL_READ_ENABLED_ENV)
    monkeypatch.delenv(purchase_consent.WRITE_ENABLED_ENV, raising=False)
    off = FastAPI()
    assert internal_routes.mount(off) is False
    assert not any(INTERNAL in getattr(r, "path", "") for r in off.routes)
    monkeypatch.setenv(purchase_consent.WRITE_ENABLED_ENV, "1")
    on = FastAPI()
    assert internal_routes.mount(on) is True
    assert [(r.path, sorted(r.methods)) for r in on.routes if INTERNAL in getattr(r, "path", "")] == [
        (f"{INTERNAL}/{{purchase_id}}/consents", ["POST"])]


@pytest.mark.skipif(_WRITE_MOUNTED_AT_IMPORT, reason="main.app was built with AGENPAS_CONSENT_WRITE_ENABLED on")
def test_main_app_with_the_write_dial_off_at_build_has_no_consent_route_or_schema():
    assert not [r for r in app.routes if getattr(r, "path", "").endswith("/consents")]
    app.openapi_schema = None
    assert not [p for p in app.openapi()["paths"] if p.endswith("/consents")]


# ── gate on ──────────────────────────────────────────────────────────────────────────────────

WRITE_KEY = "agenpas_consent_write_test_key_0123456789ab"
TERMS_URL = "https://legal.example/terms"
PRIVACY_URL = "https://legal.example/privacy"
TERMS_V = "terms-2026-11"
PRIVACY_V = "privacy-2026-11"
SECRET = "offer_secret_for_tests_only_0123456789abcdef"
#: The fixtures whose hosted page the gate withholds, and the step each asks for.
GATED = {"R_enroll": "card_binding", "R_approve": "approval", "A_bind": "card_binding", "A_approve": "approval"}
#: The approval consent may also be taken while the rail is pricing.
LOCKING = {"R_quoting": "approval", "A_quoting": "approval"}


@pytest.fixture
def gate(monkeypatch):
    monkeypatch.setenv(purchase_consent.GATE_ENV, "1")
    monkeypatch.setenv(purchase_consent.WRITE_ENABLED_ENV, "1")
    monkeypatch.setenv(purchase_consent.TERMS_URL_ENV, TERMS_URL)
    monkeypatch.setenv(purchase_consent.TERMS_VERSION_ENV, TERMS_V)
    monkeypatch.setenv(purchase_consent.PRIVACY_URL_ENV, PRIVACY_URL)
    monkeypatch.setenv(purchase_consent.PRIVACY_VERSION_ENV, PRIVACY_V)
    monkeypatch.setenv(purchase_consent.OFFER_SECRET_ENV, SECRET)
    monkeypatch.setenv(internal_routes.CONSENT_KEY_ENV, WRITE_KEY)
    return monkeypatch


def _gated_urls() -> List[str]:
    return [url for key, url in URLS.items() if key != "A_3ds"]


async def _consent(ids, name: str, step: Optional[str] = None, epoch: Optional[int] = None) -> None:
    rail_id = ids[name]
    rail = "reap" if rail_id.startswith("rp_") else "a2a"
    step = step or GATED.get(name) or LOCKING[name]
    await consents_db.record(
        rail=rail, rail_purchase_id=rail_id, agent_id=AGENT, step=step,
        approval_epoch=purchase_consent.approval_epoch(rail, step) if epoch is None else epoch,
        terms_version=TERMS_V, privacy_version=PRIVACY_V, terms_url=TERMS_URL, privacy_url=PRIVACY_URL,
        offer_issued_at=datetime.now(timezone.utc))


def _without_consent_block(text: str) -> str:
    status, _, body = text.partition(" ")
    data = json.loads(body)
    data.pop("consent", None)
    return f"{status} {json.dumps(data, separators=(',', ':'), ensure_ascii=False)}"


def _body(text: str) -> Dict[str, Any]:
    return json.loads(text.partition(" ")[2])


async def test_gate_on_and_unconsented_no_card_or_approval_url_appears_on_any_surface(gate):
    golden = json.loads(GOLDEN_OFF.read_text(encoding="utf-8"))
    ids = await _fixtures()
    surfaces = await _surfaces(ids)
    assert sorted(surfaces) == sorted(golden)  # every event still fires (action_required included)
    everything = json.dumps(surfaces)
    for url in _gated_urls():
        assert url not in everything, url
        # not even its path
        assert url.split("/", 3)[3] not in everything, url
    for name, step in GATED.items():
        door = _body(surfaces[f"door:{name}"])
        golden_door = _body(golden[f"door:{name}"])
        assert door["next_action"] == {"kind": step, "expires_at": golden_door["next_action"]["expires_at"],
                                       "consent_required": True}
        assert door["detail"]["buyer_step"] == {**door["next_action"], "available": True}
        assert "hosted_url" not in door["detail"]
        # the deadline stays
        assert door["detail"]["hosted_url_expires_at"] == golden_door["detail"]["hosted_url_expires_at"]
        event = surfaces[f"event:{name}"]
        assert event.startswith("purchase.action_required pending None ")
        assert json.loads(event.split(" ", 4)[4])["next_action"]["consent_required"] is True
        internal = _body(surfaces[f"internal:{name}"])
        assert {k: v for k, v in internal.items() if k != "consent"} == door
        assert internal["consent"]["step"] == step and internal["consent"]["satisfied"] is False
        assert internal["consent"]["available"] is True and set(internal["consent"]["offer"]) == {"id", "issued_at"}
        assert internal["consent"]["min_dwell_seconds"] == 3
        assert re.fullmatch(r"[0-9a-f]{64}", internal["consent"]["offer"]["id"])
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", internal["consent"]["offer"]["issued_at"])
        if name.startswith("R_"):
            assert _body(surfaces[f"reap:{name}"]) == door["detail"]
    for name, step in LOCKING.items():
        internal = _body(surfaces[f"internal:{name}"])
        assert internal["consent"]["step"] == step and "offer" in internal["consent"]
        assert _without_consent_block(surfaces[f"internal:{name}"]) == _without_consent_block(golden[f"internal:{name}"])
    # Everything that carries no card / approval page is main's body: authenticate (3DS) is NEVER gated.
    untouched = [k for k in golden if k.split(":", 1)[1] not in GATED and not k.endswith(":list")
                 and not (k.startswith("internal:") and k.split(":", 1)[1] in LOCKING)]
    assert "door:A_3ds" in untouched and "internal:A_3ds" in untouched and "event:A_bind" not in untouched
    for key in untouched:
        assert surfaces[key] == golden[key], key
    assert URLS["A_3ds"] in surfaces["door:A_3ds"]


async def test_consented_every_surface_is_todays_body(gate):
    golden = json.loads(GOLDEN_OFF.read_text(encoding="utf-8"))
    ids = await _fixtures()
    for name in list(GATED) + list(LOCKING):
        if name in LOCKING:
            continue
        await _consent(ids, name)
    surfaces = await _surfaces(ids)
    for key in golden:
        if key.startswith("internal:"):
            assert _without_consent_block(surfaces[key]) == _without_consent_block(golden[key]), key
        else:
            assert surfaces[key] == golden[key], key
    for name in GATED:
        assert _body(surfaces[f"internal:{name}"])["consent"]["satisfied"] is True
        assert "offer" not in _body(surfaces[f"internal:{name}"])["consent"]


async def test_an_approval_consent_from_another_epoch_or_the_card_step_does_not_open_the_approval(gate):
    ids = await _fixtures()
    await _consent(ids, "A_approve", epoch=2)
    await _consent(ids, "A_approve", step="card_binding")
    await _consent(ids, "R_approve", epoch=0)
    for name in ("A_approve", "R_approve"):
        body = (await _request("GET", f"{DOOR}/{ids[name]}")).json()
        assert body["next_action"]["consent_required"] is True and URLS[name] not in json.dumps(body)
    await _consent(ids, "A_approve")
    body = (await _request("GET", f"{DOOR}/{ids['A_approve']}")).json()
    assert body["next_action"]["url"] == URLS["A_approve"]


async def test_another_agents_consent_does_not_open_the_page(gate):
    ids = await _fixtures()
    await consents_db.record(
        rail="reap", rail_purchase_id=ids["R_approve"], agent_id="agent_someone_else", step="approval",
        approval_epoch=1, terms_version=TERMS_V, privacy_version=PRIVACY_V, terms_url=TERMS_URL,
        privacy_url=PRIVACY_URL, offer_issued_at=datetime.now(timezone.utc))
    body = (await _request("GET", f"{DOOR}/{ids['R_approve']}")).json()
    assert body["next_action"]["consent_required"] is True


async def test_a_consent_read_that_fails_withholds_every_page(gate, monkeypatch):
    ids = await _fixtures()
    for name in GATED:
        await _consent(ids, name)

    async def _broken(*a, **k):
        raise RuntimeError("consent table unreadable")

    monkeypatch.setattr(consents_db, "consents_for", _broken)
    surfaces = await _surfaces(ids)
    everything = json.dumps(surfaces)
    for url in _gated_urls():
        assert url not in everything
    for name in GATED:
        consent = _body(surfaces[f"internal:{name}"])["consent"]
        assert consent["available"] is False and consent["satisfied"] is False and "offer" not in consent


@pytest.mark.parametrize("missing", [purchase_consent.TERMS_URL_ENV, purchase_consent.PRIVACY_VERSION_ENV,
                                     purchase_consent.OFFER_SECRET_ENV])
async def test_gate_on_without_its_configuration_fails_closed(gate, missing):
    gate.delenv(missing)
    ids = await _fixtures()
    for name in GATED:
        body = (await _internal(ids[name])).json()
        assert "url" not in body["next_action"] and body["consent"]["available"] is False
        assert "offer" not in body["consent"]


@pytest.mark.parametrize("value", ["short", "http://legal.example/terms", "https://user@legal.example/terms"])
async def test_a_malformed_legal_url_or_short_secret_is_unconfigured(gate, value):
    if value == "short":
        gate.setenv(purchase_consent.OFFER_SECRET_ENV, "x" * 31)
    else:
        gate.setenv(purchase_consent.TERMS_URL_ENV, value)
    assert purchase_consent.config() is None


async def test_gate_on_with_the_write_off_offers_nothing(gate):
    gate.delenv(purchase_consent.WRITE_ENABLED_ENV)
    ids = await _fixtures()
    body = (await _internal(ids["R_approve"])).json()
    assert body["consent"]["available"] is False and "offer" not in body["consent"]
    assert "url" not in body["next_action"]


async def test_states_without_a_consent_step_carry_no_consent_block(gate):
    ids = await _fixtures()
    for name in ("R_resolving", "R_processing", "R_completed", "A_3ds", "A_completed"):
        assert "consent" not in (await _internal(ids[name])).json(), name


async def test_each_list_route_reads_the_consents_once_per_page(gate, monkeypatch):
    ids = await _fixtures()
    await _consent(ids, "R_approve")
    calls = []
    real = consents_db.consents_for

    async def _spy(agent_id, rail_purchase_ids):
        calls.append(sorted(rail_purchase_ids))
        return await real(agent_id, rail_purchase_ids)

    monkeypatch.setattr(consents_db, "consents_for", _spy)
    door = await _request("GET", f"{DOOR}?limit=50")
    assert door.status_code == 200 and len(calls) == 1 and calls[0] == sorted(ids.values())
    text = door.text
    assert URLS["R_approve"] in text and URLS["R_enroll"] not in text and URLS["A_bind"] not in text
    calls.clear()
    reap = await _request("GET", f"{REAP}?limit=50")
    assert reap.status_code == 200 and len(calls) == 1
    assert calls[0] == sorted(v for v in ids.values() if v.startswith("rp_"))
    assert URLS["R_approve"] in reap.text and URLS["R_enroll"] not in reap.text


async def test_with_the_gate_off_nothing_reads_the_consent_table(monkeypatch):
    ids = await _fixtures()

    async def _forbidden(*a, **k):
        raise AssertionError("the consent table was read with the gate off")

    monkeypatch.setattr(consents_db, "consents_for", _forbidden)
    await _surfaces(ids)


# ── the consent write ────────────────────────────────────────────────────────────────────────


def _offer(rail_id: str, step: str, *, age: float = 10, epoch: Optional[int] = None, agent: str = AGENT,
           cfg: Any = None) -> Dict[str, str]:
    rail = "reap" if rail_id.startswith("rp_") else "shop_pay" if rail_id.startswith("sp_") else "a2a"
    issued = purchase_consent.issued_at_text(datetime.now(timezone.utc) - timedelta(seconds=age))
    cfg = cfg or purchase_consent.config()
    return {
        "step": step,
        "offer_id": purchase_consent.offer_id(cfg, agent_id=agent, rail=rail, rail_purchase_id=rail_id, step=step,
                                              epoch=purchase_consent.approval_epoch(rail, step) if epoch is None else epoch,
                                              issued_at=issued),
        "issued_at": issued, "terms_version": TERMS_V, "privacy_version": PRIVACY_V,
    }


async def _post(purchase_id: str, body: Any, *, key: Optional[str] = WRITE_KEY, agent: str = AGENT,
                raw: Optional[bytes] = None) -> httpx.Response:
    headers = {"X-Agenpas-Agent-Id": agent, "Content-Type": "application/json"}
    if key is not None:
        headers["X-Internal-Key"] = key
    content = raw if raw is not None else json.dumps(body).encode()
    return await _request("POST", f"{INTERNAL}/{purchase_id}/consents", agent=False, headers=headers, content=content)


async def _rows() -> List[Dict[str, Any]]:
    return [dict(r) for r in await database.fetch_all("SELECT * FROM agent_purchase_consents")]


async def test_the_offer_the_read_shows_records_a_consent_once_and_opens_the_page(gate):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    ids = await _fixtures()
    for name, step in GATED.items():
        rail_id = ids[name]
        consent = (await _internal(rail_id)).json()["consent"]
        body = {"step": step, "offer_id": consent["offer"]["id"], "issued_at": consent["offer"]["issued_at"],
                "terms_version": consent["terms_version"], "privacy_version": consent["privacy_version"]}
        first = await _post(rail_id, body)
        assert first.status_code == 201, first.text
        assert first.json()["created"] is True and first.json()["consent"]["step"] == step
        assert first.json()["consent"]["evidence"] == "link_holder_on_pivota_page"
        again = await _post(rail_id, body)
        assert again.status_code == 200 and again.json()["created"] is False
        assert again.json()["consent"] == first.json()["consent"]
        door = (await _request("GET", f"{DOOR}/{rail_id}")).json()
        assert door["next_action"]["url"] == URLS[name]
        assert (await _internal(rail_id)).json()["consent"]["satisfied"] is True
    rows = await _rows()
    assert len(rows) == len(GATED)
    by_rail_id = {r["rail_purchase_id"]: r for r in rows}
    parents = {r["rail_purchase_id"]: r["id"] for r in await database.fetch_all("SELECT * FROM agent_purchases")}
    for name, step in GATED.items():
        row = by_rail_id[ids[name]]
        assert (row["step"], row["agent_id"], row["terms_url"], row["privacy_url"]) == (step, AGENT, TERMS_URL, PRIVACY_URL)
        assert row["purchase_id"] == parents[ids[name]]
        assert row["approval_epoch"] == (0 if step == "card_binding" else 1)
    # The card step's row names the rail's card-side ref; the approval's names none.
    assert by_rail_id[ids["R_enroll"]]["rail_buyer_ref"] == "re_consent_gate_1"
    member = (await database.fetch_one("SELECT member_id FROM a2a_rail_purchases WHERE id = :i", {"i": ids["A_bind"]}))[0]
    assert by_rail_id[ids["A_bind"]]["rail_buyer_ref"] == member
    assert by_rail_id[ids["R_approve"]]["rail_buyer_ref"] is None
    # No PII in any row.
    text = json.dumps([{k: str(v) for k, v in r.items()} for r in rows])
    for leaked in (EMAIL, STREET, _owner()):
        assert leaked not in text


async def test_a_parent_id_is_normalised_to_the_rail_id(gate):
    ids = await _fixtures()
    parent = (await database.fetch_one("SELECT id FROM agent_purchases WHERE rail_purchase_id = :i",
                                       {"i": ids["R_approve"]}))["id"]
    answer = await _post(parent, _offer(ids["R_approve"], "approval"))
    assert answer.status_code == 201, answer.text
    [row] = await _rows()
    assert (row["rail"], row["rail_purchase_id"], row["purchase_id"]) == ("reap", ids["R_approve"], parent)


async def test_the_write_does_not_need_the_parent_and_heals_it(gate):
    ids = await _fixtures()
    await database.execute("DELETE FROM agent_purchases WHERE rail_purchase_id = :i", {"i": ids["A_approve"]})
    answer = await _post(ids["A_approve"], _offer(ids["A_approve"], "approval"))
    assert answer.status_code == 201, answer.text
    parent = await database.fetch_one("SELECT id FROM agent_purchases WHERE rail_purchase_id = :i", {"i": ids["A_approve"]})
    [row] = await _rows()
    assert parent is not None and row["purchase_id"] == parent["id"]


async def test_the_approval_consent_may_be_taken_while_the_rail_is_pricing(gate):
    ids = await _fixtures()
    for name in LOCKING:
        answer = await _post(ids[name], _offer(ids[name], "approval"))
        assert answer.status_code == 201, (name, answer.text)
    # ... and it holds once the rail moves on to the approval page (the same epoch).
    await database.execute(
        "UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', buyer_action_kind = 'approval', "
        "buyer_action_url = :u, buyer_action_expires_at = :f WHERE id = :i",
        {"u": URLS["A_approve"], "f": FUTURE, "i": ids["A_quoting"]})
    body = (await _request("GET", f"{DOOR}/{ids['A_quoting']}")).json()
    assert body["next_action"]["url"] == URLS["A_approve"]


async def _refused(purchase_id, body, status, error, **kwargs):
    answer = await _post(purchase_id, body, **kwargs)
    assert answer.status_code == status, answer.text
    payload = answer.json()
    reason = payload.get("error") if isinstance(payload.get("error"), str) else (payload.get("detail") or {}).get("error")
    assert reason == error, payload
    assert await _rows() == []
    return answer


async def test_refusals_write_nothing(gate):
    ids = await _fixtures()
    approve = ids["R_approve"]
    good = _offer(approve, "approval")
    # wrong step for the state
    await _refused(approve, _offer(approve, "card_binding"), 409, "consent_stale")
    await _refused(ids["R_resolving"], _offer(ids["R_resolving"], "card_binding"), 409, "consent_stale")
    # a final purchase
    await _refused(ids["R_completed"], _offer(ids["R_completed"], "approval"), 409, "consent_stale")
    await _refused(ids["A_completed"], _offer(ids["A_completed"], "approval"), 409, "consent_stale")
    # another agent's purchase is the same 404 as none
    await _refused(approve, good, 404, "purchase_not_found", agent="agent_someone_else")
    await _refused("rp_" + "0" * 24, _offer("rp_" + "0" * 24, "approval"), 404, "purchase_not_found")
    # a stale version
    await _refused(approve, {**good, "terms_version": "terms-2026-10"}, 409, "consent_stale")
    await _refused(approve, {**good, "privacy_version": "privacy-2026-10"}, 409, "consent_stale")
    # a bad HMAC: forged, for another purchase, another step's, another epoch's, a shifted issued_at
    await _refused(approve, {**good, "offer_id": "0" * 64}, 400, "consent_refused")
    await _refused(approve, {**_offer(ids["A_approve"], "approval"), "offer_id": _offer(ids["A_approve"], "approval")["offer_id"]},
                   400, "consent_refused")
    await _refused(approve, _offer(approve, "approval", epoch=2), 400, "consent_refused")
    shifted = dict(good)
    shifted["issued_at"] = purchase_consent.issued_at_text(
        purchase_consent.parse_issued_at(good["issued_at"]) - timedelta(seconds=60))
    await _refused(approve, shifted, 400, "consent_refused")
    # dwell too short, and an offer too old
    await _refused(approve, _offer(approve, "approval", age=1), 409, "consent_too_soon")
    await _refused(approve, _offer(approve, "approval", age=-30), 409, "consent_too_soon")
    await _refused(approve, _offer(approve, "approval", age=1801), 409, "consent_stale")
    # malformed bodies
    for bad in ({**good, "extra": "x"}, {k: v for k, v in good.items() if k != "step"}, {**good, "step": "pay"},
                {**good, "offer_id": "ZZ"}, {**good, "issued_at": "2026-11-18 00:00:00"}, {**good, "step": 1},
                {**good, "terms_version": "has space"}, [good], "x"):
        await _refused(approve, bad, 400, "consent_refused")
    await _refused(approve, None, 400, "consent_refused", raw=b"{not json")
    await _refused(approve, None, 400, "consent_refused", raw=json.dumps({**good, "pad": "y" * 1100}).encode())


async def test_missing_configuration_or_secret_refuses_the_write(gate):
    ids = await _fixtures()
    good = _offer(ids["R_approve"], "approval")
    for name in (purchase_consent.OFFER_SECRET_ENV, purchase_consent.TERMS_URL_ENV):
        value = os.environ[name]
        gate.delenv(name)
        await _refused(ids["R_approve"], good, 503, "consent_unavailable")
        gate.setenv(name, value)


async def test_the_write_has_its_own_key_and_never_takes_the_read_key(gate):
    ids = await _fixtures()
    good = _offer(ids["R_approve"], "approval")
    for key in (None, "", "wrong", READ_KEY, WRITE_KEY + "x"):
        await _refused(ids["R_approve"], good, 401, "unauthorized", key=key)
    gate.setenv(internal_routes.CONSENT_KEY_ENV, "k" * 31)
    await _refused(ids["R_approve"], good, 503, "internal_key_not_configured", key="k" * 31)
    gate.setenv(internal_routes.CONSENT_KEY_ENV, READ_KEY)  # a write key that is the read key is no write key
    await _refused(ids["R_approve"], good, 503, "internal_key_not_configured", key=READ_KEY)


async def test_with_the_write_dial_off_the_write_is_the_unknown_route_404(gate):
    ids = await _fixtures()
    gate.delenv(purchase_consent.WRITE_ENABLED_ENV)
    answer = await _post(ids["R_approve"], _offer(ids["R_approve"], "approval"))
    unknown = await _request("POST", "/agent/internal/commerce/no-such-route/x", agent=False)
    assert answer.status_code == unknown.status_code == 404
    assert {k: v for k, v in answer.json().items() if k != "metadata"} == {
        k: v for k, v in unknown.json().items() if k != "metadata"}
    assert await _rows() == []


@pytest.mark.parametrize("agent", ["", "agent with spaces", "a" * 129])
async def test_the_write_needs_the_agent_id(gate, agent):
    ids = await _fixtures()
    await _refused(ids["R_approve"], _offer(ids["R_approve"], "approval"), 400, "agent_id_required", agent=agent)


# ── invariants ───────────────────────────────────────────────────────────────────────────────


def _source_files():
    for path in _REPO.rglob("*"):
        if path.suffix not in (".py", ".sql") or any(part in (".git", ".venv", "node_modules") for part in path.parts):
            continue
        yield path


def test_nothing_updates_or_deletes_a_consent():
    """INSERT-ONLY: the only statement that removes a consent is the down migration's DROP TABLE."""
    pattern = re.compile(r"(UPDATE|DELETE\s+FROM|TRUNCATE(\s+TABLE)?)\s+agent_purchase_consents\b", re.I)
    hits = []
    for path in _source_files():
        rel = path.relative_to(_REPO).as_posix()
        if rel.startswith("tests/"):
            continue
        text = path.read_text("utf-8", errors="replace")
        if pattern.search(text):
            hits.append(rel)
    assert hits == []
    # ... nor an upsert that rewrites one.
    upsert = re.compile(r"INSERT\s+INTO\s+agent_purchase_consents\b(?:(?!\"\"\"|;).)*?DO\s+UPDATE", re.I | re.S)
    assert [p.relative_to(_REPO).as_posix() for p in _source_files()
            if not p.relative_to(_REPO).as_posix().startswith("tests/")
            and upsert.search(p.read_text("utf-8", errors="replace"))] == []
    assert upsert.search("INSERT INTO agent_purchase_consents (id) VALUES (:id) ON CONFLICT (id) DO UPDATE SET id = 1")
    statements = [v for k, v in vars(consents_db).items()
                  if isinstance(v, str) and k.isupper() and k.endswith(("_SQL", "_SQL_SQLITE"))]
    assert len(statements) >= 6
    assert all(not re.search(r"\b(UPDATE|DELETE)\b|DO\s+UPDATE", sql, re.I) for sql in statements)
    down = (_REPO / "db/migrations/down/289_agent_purchase_consents_down.sql").read_text("utf-8")
    assert "DROP TABLE IF EXISTS agent_purchase_consents" in down


#: A raw-SQL writer of A2A `state = 'quoting'` inside an UPDATE's SET (bounded by WHERE, a string's end or `;`,
#: so a WHERE `state = 'quoting'` of the next statement in the same file is not mistaken for one).
_RAW_QUOTING_WRITE = re.compile(
    r"UPDATE\s+(?:(?:public|main)\.)?a2a_rail_purchases\s+SET\b(?:(?!\bWHERE\b|\"\"\"|'''|;).)*?\bstate\s*=\s*'quoting'", re.I | re.S)


async def test_the_a2a_re_quote_edge_is_closed_and_nothing_writes_it_in_raw_sql():
    """THE APPROVAL EPOCH RESTS ON THIS (services/payment_orchestration/purchase_consent.approval_epoch): every
    A2A purchase enters `quoting` once, so its approval consent binds to its one approval. The ledger refuses
    `awaiting_authorization -> quoting` before any SQL; re-adding it needs an approval epoch on
    agent_purchase_consents. Test fixtures that set a state by hand (tests/) are not writers.

    ONE RAW WRITER IS NAMED: the buyer's way back from "Add a new card" to the saved cards. It takes the edge the ledger already
    allows for a new card (`needs_payment_method -> quoting`, or stays in `quoting`), always before the one approval: never from
    `awaiting_authorization`, and never on a row whose card is confirmed or whose token was asked for."""
    assert "quoting" not in a2a_ledger.ALLOWED_TRANSITIONS["awaiting_authorization"]
    with pytest.raises(ValueError, match="illegal transition"):
        await a2a_ledger.transition_as_holder("ap_" + "0" * 24, "w1", from_states=["awaiting_authorization"],
                                              to_state="quoting")
    hits = []
    for path in _source_files():
        rel = path.relative_to(_REPO).as_posix()
        if rel.startswith("tests/"):
            continue
        text = path.read_text("utf-8", errors="replace")
        text = text.replace(a2a_ledger._BACK_TO_SAVED_CARDS_SQL, "", 1) if rel == "db/a2a_rail_ledger.py" else text
        hits += [f"{rel}:{text[:m.start()].count(chr(10)) + 1}" for m in _RAW_QUOTING_WRITE.finditer(text)]
    assert hits == []
    back = [sql for name, sql in vars(a2a_ledger).items() if name.startswith("_BACK_TO_SAVED_CARDS")]
    assert len(back) == 4
    for sql in back:
        assert len(_RAW_QUOTING_WRITE.findall(sql)) == 1
        where = sql.split("WHERE", 1)[1]
        assert re.findall(r"\bstate\s*(?:=|IN)\s*(\([^)]*\)|'[^']*')", where) == ["('quoting', 'needs_payment_method')"]
        assert "card_confirmed_at IS NULL" in where and "payment_token_id IS NULL" in where and " OR state" not in where
    assert "quoting" in a2a_ledger.ALLOWED_TRANSITIONS["needs_payment_method"]
    # The scan sees what it is for, and not a WHERE.
    assert _RAW_QUOTING_WRITE.search("UPDATE a2a_rail_purchases\n   SET updated_at = now(), state='quoting' WHERE id = :i")
    assert not _RAW_QUOTING_WRITE.search("UPDATE a2a_rail_purchases SET x = 1 WHERE id = :i AND state = 'quoting'")


async def test_pii_scrubs_and_expiry_sweeps_leave_the_consents(gate):
    ids = await _fixtures()
    for name in GATED:
        await _consent(ids, name)
    before = sorted((await _rows()), key=lambda r: r["id"])
    # Make every purchase old enough for each sweep to act on it.
    for table in ("reap_agentic_purchases", "a2a_rail_purchases"):
        await database.execute(f"UPDATE {table} SET created_at = '2020-01-01 00:00:00', "
                               f"state_entered_at = '2020-01-01 00:00:00', updated_at = '2020-01-01 00:00:00'")
    moved = await reap_ledger.expire_overdue_purchases(max_age_seconds=60, enrollment_grace_seconds=0)
    scrubbed = await reap_ledger.scrub_reconciling_purchase_pii(max_age_seconds=60)
    purged = await a2a_ledger.purge_stale_contact(max_age_seconds=3600)
    expired = await a2a_ledger.expire_overdue_purchases(max_age_seconds=60, max_lifetime_seconds=60)
    assert moved or scrubbed
    assert purged or expired
    assert sorted((await _rows()), key=lambda r: r["id"]) == before


def test_the_migration_holds_the_modules_ddl():
    # 289 built the table with the two-step CHECK; 293 widens it (its DROP + ADD is the module's widening); 317 widens
    # both lists (tests/test_agent_purchase_consents_317_postgres.py runs it against the module on Postgres).
    migration = " ".join((_REPO / "db/migrations/289_agent_purchase_consents.sql").read_text("utf-8").split())
    as_289 = (consents_db._CREATE_TABLE_PG.replace(consents_db._STEP_CHECK, consents_db._STEP_CHECK_289)
              .replace(consents_db._RAIL_CHECK, consents_db._RAIL_CHECK_289))
    assert consents_db._STEP_CHECK in consents_db._CREATE_TABLE_PG and consents_db._RAIL_CHECK in consents_db._CREATE_TABLE_PG
    for statement in (as_289, consents_db._CREATE_UNIQUE_INDEX):
        assert " ".join(statement.split()) in migration
    widen = " ".join((_REPO / "db/migrations/293_agent_purchase_consents_shipping_step.sql").read_text("utf-8").split())
    assert " ".join(consents_db._WIDEN_STEP_CHECK_DDL.split()) in widen
    assert "SET LOCAL lock_timeout" in widen
    down = (_REPO / "db/migrations/down/293_agent_purchase_consents_shipping_step_down.sql").read_text("utf-8")
    assert consents_db._STEP_CHECK_289 in down
    # Always run by hand (the runner never reads down/): ONE transaction of its own, so a failing ADD never
    # leaves the table without a step CHECK.
    statements = [line.strip() for line in down.splitlines() if line.strip() and not line.startswith("--")]
    assert statements[0] == "BEGIN;" and statements[1].startswith("SET LOCAL lock_timeout")
    assert statements[-1] == "COMMIT;"
    up_317 = " ".join((_REPO / "db/migrations/317_agent_purchase_consents_shop_pay.sql.disabled").read_text("utf-8").split())
    for text in (consents_db._RAIL_CHECK, consents_db._STEP_CHECK, consents_db._RAIL_CHECK_PG_DEF, consents_db._STEP_CHECK_PG_DEF):
        assert text in up_317, text


def test_the_step_check_lists_the_python_steps_and_the_new_step_fits_its_column():
    assert consents_db._STEP_CHECK == "step::text IN (" + ", ".join(f"'{s}'" for s in consents_db.STEPS) + ")"
    assert consents_db._RAIL_CHECK == "rail::text IN (" + ", ".join(f"'{r}'" for r in consents_db.RAILS) + ")"
    assert consents_db.STEPS[2] == purchase_consent.SHIPPING_STEP == "shipping_address"
    assert len(purchase_consent.SHIPPING_STEP) == 16 and "step VARCHAR(16) NOT NULL" in consents_db._CREATE_TABLE_PG
    assert all(len(s) <= 16 for s in consents_db.STEPS) and "rail VARCHAR(16) NOT NULL" in consents_db._CREATE_TABLE_PG
    from services.payment_orchestration import shop_pay_login

    assert consents_db.STEPS[-1] == shop_pay_login.CONSENT_STEP == "wallet_sign_in"
    # SQLite has no `::` cast: its table drops it, nothing else.
    assert "::" not in consents_db._CREATE_TABLE_SQLITE


def test_the_checks_are_the_python_vocabularies():
    ddl = consents_db._CREATE_TABLE_PG
    def values(name):
        match = re.search(rf"CONSTRAINT {name} CHECK \(\w+(?:::text)? IN \(([^)]*)\)\)", ddl)
        return tuple(v.strip().strip("'") for v in match.group(1).split(","))
    assert values("ck_agent_purchase_consents_step") == consents_db.STEPS
    assert values("ck_agent_purchase_consents_evidence") == consents_db.EVIDENCE
    assert values("ck_agent_purchase_consents_rail") == consents_db.RAILS


def test_the_offer_hmac_binds_every_field():
    cfg = purchase_consent.ConsentConfig(TERMS_URL, TERMS_V, PRIVACY_URL, PRIVACY_V, SECRET.encode())
    base = dict(agent_id=AGENT, rail="reap", rail_purchase_id="rp_" + "1" * 24, step="approval", epoch=1,
                issued_at="2026-11-18T00:00:00Z")
    first = purchase_consent.offer_id(cfg, **base)
    variants = [dict(base, agent_id="agent_other"), dict(base, rail="a2a"), dict(base, rail_purchase_id="rp_" + "2" * 24),
                dict(base, step="card_binding"),
                dict(base, epoch=2), dict(base, issued_at="2026-11-18T00:00:01Z")]
    seen = {first}
    for v in variants:
        seen.add(purchase_consent.offer_id(cfg, **v))
    for other in (purchase_consent.ConsentConfig(TERMS_URL + "x", TERMS_V, PRIVACY_URL, PRIVACY_V, SECRET.encode()),
                  purchase_consent.ConsentConfig(TERMS_URL, TERMS_V + "x", PRIVACY_URL, PRIVACY_V, SECRET.encode()),
                  purchase_consent.ConsentConfig(TERMS_URL, TERMS_V, PRIVACY_URL + "x", PRIVACY_V, SECRET.encode()),
                  purchase_consent.ConsentConfig(TERMS_URL, TERMS_V, PRIVACY_URL, PRIVACY_V + "x", SECRET.encode()),
                  purchase_consent.ConsentConfig(TERMS_URL, TERMS_V, PRIVACY_URL, PRIVACY_V, SECRET.encode() + b"x")):
        seen.add(purchase_consent.offer_id(other, **base))
    assert len(seen) == 1 + len(variants) + 5
    assert SECRET not in repr(cfg)
    # LENGTH-PREFIXED: two field lists that concatenate to the same bytes are different offers.
    for left, right in ((dict(base, agent_id="a", rail="bc"), dict(base, agent_id="ab", rail="c")),
                        (dict(base, rail="a", rail_purchase_id="bc"), dict(base, rail="ab", rail_purchase_id="c")),
                        (dict(base, step="x", epoch=12), dict(base, step="x1", epoch=2))):
        assert purchase_consent.offer_id(cfg, **left) != purchase_consent.offer_id(cfg, **right)


@pytest.mark.parametrize("raw,expected", [("", 3), ("0", 0), ("10", 10), ("120", 120), ("121", 3), ("-1", 3),
                                          ("abc", 3), ("1.5", 3), ("99999", 3)])
def test_the_dwell_setting(monkeypatch, raw, expected):
    monkeypatch.setenv(purchase_consent.MIN_DWELL_ENV, raw)
    assert purchase_consent.min_dwell_seconds() == expected


async def test_the_db_layer_records_once_and_reads_by_page():
    common = dict(agent_id=AGENT, terms_version=TERMS_V, privacy_version=PRIVACY_V, terms_url=TERMS_URL,
                  privacy_url=PRIVACY_URL, offer_issued_at=datetime.now(timezone.utc))
    first, created = await consents_db.record(rail="reap", rail_purchase_id="rp_" + "1" * 24, step="approval",
                                              approval_epoch=1, **common)
    again, created_again = await consents_db.record(rail="reap", rail_purchase_id="rp_" + "1" * 24, step="approval",
                                                    approval_epoch=1, **common)
    assert created is True and created_again is False and again["id"] == first["id"]
    assert first["accepted_at"].tzinfo is not None and first["offer_issued_at"].tzinfo is not None
    await consents_db.record(rail="a2a", rail_purchase_id="ap_" + "1" * 24, step="card_binding", approval_epoch=0, **common)
    got = await consents_db.consents_for(AGENT, ["rp_" + "1" * 24, "ap_" + "1" * 24, "rp_" + "9" * 24])
    assert got == {("reap", "rp_" + "1" * 24, "approval", 1), ("a2a", "ap_" + "1" * 24, "card_binding", 0)}
    assert await consents_db.consents_for("agent_other", ["rp_" + "1" * 24]) == frozenset()
    assert await consents_db.consents_for(AGENT, []) == frozenset()
    with pytest.raises(ValueError):
        await consents_db.record(rail="reap", rail_purchase_id="rp_x", step="pay", approval_epoch=1, **common)


def test_the_prepare_gate_collects_the_postgres_statements():
    import importlib.util

    spec = importlib.util.spec_from_file_location("_gate", _REPO / "tests/test_repo_sql_prepare_postgres.py")
    prepare_gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prepare_gate)
    collected = [" ".join(str(sql).split()) for _where, sql in prepare_gate.collect_statements()]
    for statement in (consents_db._INSERT_SQL, consents_db._SELECT_ONE_SQL, consents_db._SELECT_FOR_PURCHASES_SQL,
                      consents_db._SELECT_REAP_FOR_AGENT_SQL, consents_db._SELECT_A2A_FOR_AGENT_SQL,
                      consents_db._CREATE_TABLE_PG):
        assert " ".join(statement.split()) in collected, statement.strip().splitlines()[0]


# ── review round: `available` means the POST can succeed; Reap contact re-entry; events; recover / resume ──


async def _offered(ids, name: str) -> Dict[str, Any]:
    return (await _internal(ids[name])).json()["consent"]


async def test_available_is_true_only_when_the_write_can_succeed(gate):
    ids = await _fixtures()
    ready = await _offered(ids, "R_approve")
    assert ready["available"] is True and "offer" in ready

    def _not_ready(consent):
        assert consent["available"] is False and "offer" not in consent, consent

    # the write route not registered on this app (its dial was off at startup)
    gate.setattr(purchase_consent, "_WRITE_MOUNTED", False)
    _not_ready(await _offered(ids, "R_approve"))
    gate.setattr(purchase_consent, "_WRITE_MOUNTED", True)
    # its dial turned off since
    gate.delenv(purchase_consent.WRITE_ENABLED_ENV)
    _not_ready(await _offered(ids, "R_approve"))
    gate.setenv(purchase_consent.WRITE_ENABLED_ENV, "1")
    # its key missing, short, or the read key itself
    for value in (None, "k" * 31, READ_KEY):
        if value is None:
            gate.delenv(internal_routes.CONSENT_KEY_ENV)
        else:
            gate.setenv(internal_routes.CONSENT_KEY_ENV, value)
        _not_ready(await _offered(ids, "R_approve"))
    gate.setenv(internal_routes.CONSENT_KEY_ENV, WRITE_KEY)
    assert (await _offered(ids, "R_approve"))["available"] is True
    assert internal_routes.consent_write_ready() is True


def test_mount_records_that_the_write_is_registered(monkeypatch):
    from fastapi import FastAPI

    monkeypatch.setattr(purchase_consent, "_WRITE_MOUNTED", None)
    monkeypatch.delenv(purchase_consent.WRITE_ENABLED_ENV, raising=False)
    internal_routes.mount(FastAPI())
    assert purchase_consent._WRITE_MOUNTED is False
    monkeypatch.setenv(purchase_consent.WRITE_ENABLED_ENV, "1")
    internal_routes.mount(FastAPI())
    assert purchase_consent._WRITE_MOUNTED is True


async def test_reap_contact_re_entry_offers_no_consent_and_refuses_the_write(gate):
    ids = await _fixtures()
    for column, value in (("contact_purged_at", FIXED), ("last_error_code", "contact_retention_elapsed")):
        await database.execute(f"UPDATE reap_agentic_purchases SET {column} = :v WHERE id IN (:a, :b)",
                               {"v": value, "a": ids["R_enroll"], "b": ids["R_quoting"]})
        for name, step in (("R_enroll", "card_binding"), ("R_quoting", "approval")):
            body = (await _internal(ids[name])).json()
            assert body["detail"]["contact_reentry_required"] is True
            assert body["consent"]["available"] is False and "offer" not in body["consent"]
            await _refused(ids[name], _offer(ids[name], step), 409, "consent_stale")
        await database.execute(f"UPDATE reap_agentic_purchases SET {column} = NULL WHERE id IN (:a, :b)",
                               {"a": ids["R_enroll"], "b": ids["R_quoting"]})
    # Reap does not ask for re-entry on its approval page (its exposed-checkout scrub purges the contact there):
    # the consent is still offered and accepted.
    await database.execute("UPDATE reap_agentic_purchases SET contact_purged_at = :v WHERE id = :i",
                           {"v": FIXED, "i": ids["R_approve"]})
    assert (await _offered(ids, "R_approve"))["available"] is True
    assert (await _post(ids["R_approve"], _offer(ids["R_approve"], "approval"))).status_code == 201


async def test_an_event_recorded_before_the_gate_is_handed_over_without_the_url(gate, monkeypatch):
    from services import agent_webhook_service, webhook_delivery_gate

    monkeypatch.setattr(webhook_delivery_gate, "delivery_enabled", lambda *a, **k: True)
    sent: List[Dict[str, Any]] = []

    async def _recorder(agent_id, *, event_type, payload, request_id=None, event_id=None):
        sent.append({"event_type": event_type, "payload": payload, "event_id": event_id})
        return {"status": "delivered", "delivery_id": "whd_x"}

    monkeypatch.setattr(agent_webhook_service, "emit_agent_webhook_event", _recorder)
    ids = await _fixtures()
    gate.delenv(purchase_consent.GATE_ENV)
    await purchase_events.detect()  # recorded while the gate was off: the stored payloads hold the URLs
    stored = {r["rail_purchase_id"]: json.loads(r["payload"]) for r in await database.fetch_all(
        "SELECT p.rail_purchase_id, e.payload FROM agent_purchase_events e JOIN agent_purchases p ON p.id = e.purchase_id")}
    for name in GATED:
        assert stored[ids[name]]["next_action"]["url"] == URLS[name]
    await _consent(ids, "A_approve")
    gate.setenv(purchase_consent.GATE_ENV, "1")
    await purchase_events.hand_over(worker="w_consent")
    by_id = {e["payload"]["rail_purchase_id"]: e for e in sent}
    everything = json.dumps([e["payload"] for e in sent if e["payload"]["rail_purchase_id"] != ids["A_approve"]])
    for name in ("R_enroll", "R_approve", "A_bind"):
        payload = by_id[ids[name]]["payload"]
        assert URLS[name] not in json.dumps(payload) and URLS[name] not in everything
        assert payload["next_action"] == {"kind": GATED[name], "consent_required": True,
                                          "expires_at": stored[ids[name]]["next_action"]["expires_at"]}
        assert payload["detail"]["buyer_step"]["consent_required"] is True and "hosted_url" not in payload["detail"]
    # consented: sent as stored; and nothing else is touched
    assert by_id[ids["A_approve"]]["payload"] == stored[ids["A_approve"]]
    for name in ("R_completed", "A_completed"):
        assert by_id[ids[name]]["payload"] == stored[ids[name]]
    # the stored rows are not rewritten
    again = {r["rail_purchase_id"]: json.loads(r["payload"]) for r in await database.fetch_all(
        "SELECT p.rail_purchase_id, e.payload FROM agent_purchase_events e JOIN agent_purchases p ON p.id = e.purchase_id")}
    assert again == stored


async def test_with_the_gate_off_a_stored_payload_is_handed_over_as_the_same_object():
    payload = {"state": "awaiting_buyer_authorization", "rail": "reap", "rail_purchase_id": "rp_" + "1" * 24,
               "next_action": {"kind": "approval", "url": URLS["R_approve"]}, "detail": {"hosted_url": URLS["R_approve"]}}
    assert await purchase_consent.gate_stored_payload(payload, agent_id=AGENT) is payload


async def test_a_stored_payload_whose_consent_read_fails_is_gated(gate, monkeypatch):
    async def _broken(*a, **k):
        raise RuntimeError("consent table unreadable")

    monkeypatch.setattr(consents_db, "consents_for", _broken)
    payload = {"state": "needs_payment_method", "rail": "a2a", "rail_purchase_id": "ap_" + "1" * 24,
               "next_action": {"type": "open_url", "kind": "card_binding", "url": URLS["A_bind"], "expires_at": "x"},
               "detail": {"hosted_url": URLS["A_bind"], "hosted_url_expires_at": "x"}}
    gated = await purchase_consent.gate_stored_payload(payload, agent_id=AGENT)
    assert URLS["A_bind"] not in json.dumps(gated) and gated["next_action"]["consent_required"] is True


def _create_body(key: str) -> Dict[str, Any]:
    return {"item_source": "cart_link", "merchant_domain": "merchant.example", "product_key": "pk_1", "quantity": 1,
            "buyer": {"email": EMAIL, "consent_version": "terms-2026-10",
                      "shipping_address": {"firstName": "Pat", "lastName": "Placeholder", "phone": "+15550100",
                                           "addressLine1": STREET, "city": "Placeholder City", "country": "US",
                                           "postalCode": "00000"}},
            "idempotency_key": key, "expected_unit_price_minor": 4250, "expected_currency": "USD"}


async def _recover_and_resume(ids, monkeypatch) -> Dict[str, str]:
    """name -> the recover and resume bodies (both answer with the Reap owner view verbatim)."""
    import routes.agent_commerce_reap as reap_routes

    target = {}

    async def _replayed(**kwargs):
        return target["id"]

    monkeypatch.setattr(reap_routes, "_replayed_purchase_id", _replayed)
    # resume's early answer: a contact already re-entered on an attempt that was never dispatched
    await database.execute("UPDATE reap_agentic_purchases SET dispatch_tracking_version = 1, contact_revision = 1")
    out = {}
    for name in ("R_enroll", "R_approve"):
        target["id"] = ids[name]
        recovered = await _request("POST", f"{REAP}/recover", json=_create_body(f"key-{name}"))
        resumed = await _request("POST", f"{REAP}/{ids[name]}/resume", json=_create_body(f"key-{name}"))
        assert recovered.status_code == 200 and resumed.status_code == 200, (recovered.text, resumed.text)
        got = (await _request("GET", f"{REAP}/{ids[name]}")).json()
        assert recovered.json() == got and resumed.json() == got  # the same builder as the GET
        out[name] = recovered.text + resumed.text
    return out


async def test_recover_and_resume_answer_the_reap_get_body_with_the_gate_off(monkeypatch):
    ids = await _fixtures()
    bodies = await _recover_and_resume(ids, monkeypatch)
    for name in ("R_enroll", "R_approve"):
        assert URLS[name] in bodies[name]


async def test_gate_on_recover_and_resume_carry_no_card_or_approval_url(gate, monkeypatch):
    ids = await _fixtures()
    bodies = await _recover_and_resume(ids, monkeypatch)
    everything = json.dumps(bodies)
    for url in _gated_urls():
        assert url not in everything and url.split("/", 3)[3] not in everything
    for name in ("R_enroll", "R_approve"):
        recovered = json.loads(bodies[name][:len(bodies[name]) // 2])
        assert recovered["buyer_step"]["consent_required"] is True and "hosted_url" not in recovered


# ── review round 2: webhook retries and listings, buyer_step.available, secrets, agent binding, boot log ─────


class _CapturingHttp:
    """Stands in for httpx.AsyncClient in the agent webhook sender: records each POSTed body, answers 200."""

    bodies: List[str] = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, content=None, headers=None):
        _CapturingHttp.bodies.append(content if isinstance(content, str) else content.decode())

        class _Resp:
            status_code = 200
            text = "ok"

        return _Resp()


async def _pre_gate_deliveries(ids, monkeypatch) -> Dict[str, str]:
    """Four `retrying` purchase.action_required deliveries whose stored payload holds R_approve's approval URL,
    as the sender stored them BEFORE the gate went on. Returns delivery id by use."""
    from services import agent_webhook_service as svc, webhook_delivery_gate

    body = (await _request("GET", f"{DOOR}/{ids['R_approve']}")).json()
    assert body["next_action"]["url"] == URLS["R_approve"]
    envelope = {"id": "evt_consent_1", "type": "purchase.action_required", "created_at": "2026-11-01T00:00:00+00:00",
                "data": body}
    await svc.ensure_agent_webhook_tables()
    await database.execute("DELETE FROM agent_webhook_deliveries WHERE agent_id = :a", {"a": AGENT})
    uses = {"retry": "whd_consent_retry", "loop": "whd_consent_loop", "list": "whd_consent_list",
            "manual": "whd_consent_manual"}
    for delivery_id in uses.values():
        await database.execute(
            "INSERT INTO agent_webhook_deliveries (delivery_id, agent_id, event_id, event_type, status, attempt_count, "
            "next_retry_at, destination_url, payload, request_headers) VALUES (:d, :a, 'evt_consent_1', "
            "'purchase.action_required', 'retrying', 1, :due, 'https://hooks.example/consent', :p, '{}')",
            {"d": delivery_id, "a": AGENT, "due": "2000-01-01 00:00:00" if delivery_id.endswith("loop") else "2999-01-01 00:00:00",
             "p": json.dumps(envelope)})

    async def _config(*a, **k):
        return {"destination_url": "https://hooks.example/consent", "signing_secret": "whsec_test", "enabled": True,
                "subscribed_events": ["purchase.action_required"]}

    monkeypatch.setattr(svc, "_get_or_create_raw_config", _config)
    monkeypatch.setattr(svc, "_delivery_client_options", lambda *a, **k: {})

    async def _summary(*a, **k):  # its SQL is Postgres-only (`::int`); the summary carries no payload
        return {}

    monkeypatch.setattr(svc, "get_delivery_summary", _summary)
    monkeypatch.setattr(svc.httpx, "AsyncClient", _CapturingHttp)
    monkeypatch.setattr(webhook_delivery_gate, "delivery_enabled", lambda *a, **k: True)
    _CapturingHttp.bodies = []
    return uses


async def test_a_retry_of_a_pre_gate_delivery_sends_no_url(gate, monkeypatch):
    from services import agent_webhook_service as svc

    ids = await _fixtures()
    gate.delenv(purchase_consent.GATE_ENV)
    uses = await _pre_gate_deliveries(ids, monkeypatch)
    gate.setenv(purchase_consent.GATE_ENV, "1")
    stored = (await database.fetch_one("SELECT payload FROM agent_webhook_deliveries WHERE delivery_id = :d",
                                       {"d": uses["retry"]}))["payload"]
    assert URLS["R_approve"] in stored
    result = await svc.retry_delivery(AGENT, uses["retry"])
    assert result["status"] == "delivered"
    [sent] = _CapturingHttp.bodies
    assert URLS["R_approve"] not in sent and "approve/golden1" not in sent
    data = json.loads(sent)["data"]
    assert data["next_action"]["consent_required"] is True and data["detail"]["buyer_step"]["kind"] == "approval"
    # the retry loop takes the same path
    _CapturingHttp.bodies = []
    assert await svc.process_due_retries(limit=10) == 1
    [looped] = _CapturingHttp.bodies
    assert URLS["R_approve"] not in looped


async def test_a_retry_after_the_consent_sends_todays_payload(gate, monkeypatch):
    from services import agent_webhook_service as svc

    ids = await _fixtures()
    gate.delenv(purchase_consent.GATE_ENV)
    uses = await _pre_gate_deliveries(ids, monkeypatch)
    gate.setenv(purchase_consent.GATE_ENV, "1")
    await _consent(ids, "R_approve")
    await svc.retry_delivery(AGENT, uses["retry"])
    assert json.loads(_CapturingHttp.bodies[0])["data"]["next_action"]["url"] == URLS["R_approve"]


async def test_with_the_gate_off_a_retry_sends_the_stored_payload_unchanged(monkeypatch):
    from services import agent_webhook_service as svc

    ids = await _fixtures()
    uses = await _pre_gate_deliveries(ids, monkeypatch)
    stored = json.loads((await database.fetch_one(
        "SELECT payload FROM agent_webhook_deliveries WHERE delivery_id = :d", {"d": uses["retry"]}))["payload"])
    await svc.retry_delivery(AGENT, uses["retry"])
    assert json.loads(_CapturingHttp.bodies[0])["data"] == stored["data"]


async def test_the_deliveries_list_shows_a_pre_gate_payload_without_the_url(gate, monkeypatch):
    from services import agent_webhook_service as svc

    ids = await _fixtures()
    gate.delenv(purchase_consent.GATE_ENV)
    await _pre_gate_deliveries(ids, monkeypatch)
    listed_off = await svc.list_deliveries(AGENT, limit=50)
    assert URLS["R_approve"] in json.dumps(listed_off["deliveries"], default=str)
    gate.setenv(purchase_consent.GATE_ENV, "1")
    listed = await svc.list_deliveries(AGENT, limit=50)
    text = json.dumps(listed["deliveries"], default=str)
    assert len(listed["deliveries"]) == 4 and URLS["R_approve"] not in text and "approve/golden1" not in text
    for delivery in listed["deliveries"]:
        assert delivery["payload"]["data"]["next_action"]["consent_required"] is True


async def test_the_manual_retry_route_sends_no_url(gate, monkeypatch):
    import routes.agent_webhooks as webhook_routes
    from utils.auth import get_current_user

    ids = await _fixtures()
    gate.delenv(purchase_consent.GATE_ENV)
    uses = await _pre_gate_deliveries(ids, monkeypatch)
    gate.setenv(purchase_consent.GATE_ENV, "1")

    async def _scope(*a, **k):
        return None

    monkeypatch.setattr(webhook_routes, "assert_agent_scope_or_owner", _scope)
    app.dependency_overrides[get_current_user] = lambda: {"id": "staff_test", "role": "admin"}
    try:
        answer = await _request("POST", f"/agents/{AGENT}/webhooks/deliveries/{uses['manual']}/retry", agent=False)
        listed = await _request("GET", f"/agents/{AGENT}/webhooks/deliveries?limit=50", agent=False)
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert answer.status_code == 200, answer.text
    assert listed.status_code == 200, listed.text
    for text in _CapturingHttp.bodies + [answer.text, listed.text]:
        assert URLS["R_approve"] not in text and "approve/golden1" not in text


async def test_buyer_step_says_whether_the_consent_can_be_given_now(gate, monkeypatch):
    ids = await _fixtures()

    async def _steps():
        return {name: (await _request("GET", f"{DOOR}/{ids[name]}")).json()["detail"]["buyer_step"]
                for name in GATED}

    assert all(step["available"] is True for step in (await _steps()).values())
    # mirrors the read's block, case by case
    gate.setattr(purchase_consent, "_WRITE_MOUNTED", False)
    assert all(step["available"] is False for step in (await _steps()).values())
    for name in GATED:
        assert (await _internal(ids[name])).json()["consent"]["available"] is False
    gate.setattr(purchase_consent, "_WRITE_MOUNTED", True)
    gate.setenv(internal_routes.CONSENT_KEY_ENV, READ_KEY)
    assert all(step["available"] is False for step in (await _steps()).values())
    gate.setenv(internal_routes.CONSENT_KEY_ENV, WRITE_KEY)
    gate.delenv(purchase_consent.TERMS_URL_ENV)
    assert all(step["available"] is False for step in (await _steps()).values())
    gate.setenv(purchase_consent.TERMS_URL_ENV, TERMS_URL)
    # Reap's contact re-entry on the card step
    await database.execute("UPDATE reap_agentic_purchases SET contact_purged_at = :v WHERE id = :i",
                           {"v": FIXED, "i": ids["R_enroll"]})
    steps = await _steps()
    assert steps["R_enroll"]["available"] is False and steps["R_approve"]["available"] is True
    assert (await _internal(ids["R_enroll"])).json()["consent"]["available"] is False
    # a consent read that fails
    async def _broken(*a, **k):
        raise RuntimeError("consent table unreadable")

    monkeypatch.setattr(consents_db, "consents_for", _broken)
    assert all(step["available"] is False for step in (await _steps()).values())


async def test_where_mount_never_ran_the_write_dial_says_whether_it_is_up(gate):
    """A process that never ran `mount` (a script, a test; web AND the worker both build main:app and run it):
    the environment decides."""
    gate.setattr(purchase_consent, "_WRITE_MOUNTED", None)
    assert purchase_consent.write_ready() is True
    gate.delenv(purchase_consent.WRITE_ENABLED_ENV)
    assert purchase_consent.write_ready() is False
    gate.setenv(purchase_consent.WRITE_ENABLED_ENV, "1")
    gate.setattr(purchase_consent, "_WRITE_MOUNTED", False)
    assert purchase_consent.write_ready() is False


@pytest.mark.parametrize("which", ["read", "consent"])
async def test_an_offer_secret_equal_to_a_key_is_unconfigured(gate, which):
    key = READ_KEY if which == "read" else WRITE_KEY
    gate.setenv(purchase_consent.OFFER_SECRET_ENV, key)
    assert purchase_consent.config() is None
    ids = await _fixtures()
    consent = (await _internal(ids["R_approve"])).json()["consent"]
    assert consent["available"] is False and "offer" not in consent


PREVIOUS = "previous_offer_secret_for_tests_0123456789ab"


async def test_an_offer_from_before_a_secret_rotation_is_stale_not_refused(gate):
    ids = await _fixtures()
    old_cfg = purchase_consent.ConsentConfig(TERMS_URL, TERMS_V, PRIVACY_URL, PRIVACY_V, PREVIOUS.encode())
    old_offer = _offer(ids["R_approve"], "approval", cfg=old_cfg)
    # no previous secret configured: indistinguishable from a forgery
    await _refused(ids["R_approve"], old_offer, 400, "consent_refused")
    gate.setenv(purchase_consent.OFFER_SECRET_PREVIOUS_ENV, PREVIOUS)
    await _refused(ids["R_approve"], old_offer, 409, "consent_stale")
    # a forgery is still a forgery
    await _refused(ids["R_approve"], {**old_offer, "offer_id": "0" * 64}, 400, "consent_refused")
    # the previous secret verifies only: the read mints with the current one
    offer = (await _internal(ids["R_approve"])).json()["consent"]["offer"]
    cfg = purchase_consent.config()
    assert offer["id"] == purchase_consent.offer_id(cfg, agent_id=AGENT, rail="reap", rail_purchase_id=ids["R_approve"],
                                                    step="approval", epoch=1, issued_at=offer["issued_at"])
    # an unusable previous secret is ignored
    for bad in ("short", READ_KEY, WRITE_KEY, SECRET):
        gate.setenv(purchase_consent.OFFER_SECRET_PREVIOUS_ENV, bad)
        bad_cfg = purchase_consent.ConsentConfig(TERMS_URL, TERMS_V, PRIVACY_URL, PRIVACY_V, bad.encode())
        if bad != SECRET:
            await _refused(ids["R_approve"], _offer(ids["R_approve"], "approval", cfg=bad_cfg), 400, "consent_refused")
        assert purchase_consent.previous_config(cfg) is None


async def test_an_offer_minted_for_another_agent_is_refused(gate):
    ids = await _fixtures()
    await _refused(ids["R_approve"], _offer(ids["R_approve"], "approval", agent="agent_someone_else"), 400,
                   "consent_refused")


def test_the_boot_log_states_the_gate_and_never_a_value(gate, caplog):
    import logging

    gate.setenv(purchase_consent.OFFER_SECRET_PREVIOUS_ENV, PREVIOUS)
    with caplog.at_level(logging.WARNING, logger=purchase_consent.logger.name):
        purchase_consent.log_boot_state("worker")
    [record] = [r for r in caplog.records if r.name == purchase_consent.logger.name and r.levelno == logging.WARNING]
    line = record.getMessage()
    assert "service=worker" in line and "AGENPAS_CONSENT_GATE=on" in line and "configured=yes" in line
    for value in (SECRET, PREVIOUS, WRITE_KEY, READ_KEY, TERMS_URL, TERMS_V):
        assert value not in line
    gate.delenv(purchase_consent.GATE_ENV)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=purchase_consent.logger.name):
        purchase_consent.log_boot_state("web")
    assert "AGENPAS_CONSENT_GATE=off" in caplog.records[-1].getMessage()


_A2A_RUNS = [{"A2A_RAIL_ENABLED": "1"}, {"A2A_RAIL_CREATE_ENABLED": "1"}, {"A2A_RAIL_BASE_URL": "https://rail.example"}]


@pytest.mark.parametrize("service", ["web", "worker"])
@pytest.mark.parametrize("a2a", [{}, {"A2A_RAIL_ENABLED": "0", "A2A_RAIL_CREATE_ENABLED": "", "A2A_RAIL_BASE_URL": "  "}, *_A2A_RUNS])
@pytest.mark.parametrize("gate_value, picker, pair", [
    ("1", None, True), ("1", "", True), ("1", "0", True), ("1", "1", False), (None, None, False), (None, "1", False), ("0", None, False)])
def test_the_boot_names_the_pair_of_settings_that_takes_no_a2a_purchase_where_one_can_run(
        gate, caplog, service, a2a, gate_value, picker, pair):
    import logging
    for name in ("A2A_RAIL_ENABLED", "A2A_RAIL_CREATE_ENABLED", "A2A_RAIL_BASE_URL"):
        gate.delenv(name, raising=False)
    for name, value in (*a2a.items(), (purchase_consent.GATE_ENV, gate_value), (a2a_ledger.CARD_PICKER_ENABLED_ENV, picker)):
        if value is None:
            gate.delenv(name, raising=False)
        else:
            gate.setenv(name, value)
    with caplog.at_level(logging.DEBUG, logger=purchase_consent.logger.name):
        purchase_consent.log_boot_state(service)
    named = [r for r in caplog.records if r.name == purchase_consent.logger.name and "approval_consent_missing" in r.getMessage()]
    runs = a2a in _A2A_RUNS
    assert [r.levelno for r in named] == ([logging.ERROR if runs else logging.INFO] if pair else [])
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR and r not in named]
    for line in (r.getMessage() for r in named):
        assert f"service={service}" in line and "AGENPAS_CONSENT_GATE=on" in line and "AGENPAS_CARD_PICKER_ENABLED=off" in line
        assert not any(v in line for v in (SECRET, PREVIOUS, WRITE_KEY, READ_KEY, TERMS_URL, "rail.example"))


def test_the_boot_log_states_capture_so_a_web_worker_mismatch_shows(capture, caplog):
    import logging

    def line(service: str) -> str:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=purchase_consent.logger.name):
            purchase_consent.log_boot_state(service)
        return [r for r in caplog.records if r.name == purchase_consent.logger.name][-1].getMessage()

    web = line("web")
    assert "A2A_SHIPPING_CAPTURE_ENABLED=on" in web and "consent_givable=yes" in web
    assert "shipping_capture=on" in web
    # The worker missing the consent key: capture is off there, and its boot line says so.
    capture.delenv(purchase_consent.CONSENT_KEY_ENV)
    worker = line("worker")
    assert "service=worker" in worker and "consent_givable=no" in worker and "shipping_capture=off" in worker
    capture.delenv("A2A_SHIPPING_CAPTURE_ENABLED")
    assert "A2A_SHIPPING_CAPTURE_ENABLED=off" in line("worker")
    for value in (SECRET, WRITE_KEY, READ_KEY, TERMS_URL, TERMS_V, PRIVACY_URL, PRIVACY_V):
        assert value not in web and value not in worker


def test_main_logs_the_gate_at_boot_on_every_service():
    source = (_REPO / "main.py").read_text("utf-8")
    assert "log_boot_state(_consent_service_name() or \"web\")" in source
    assert purchase_consent.READ_KEY_ENV == internal_routes.INTERNAL_KEY_ENV



# ── P3-A: `buyer_step.available` is a live read's only; purchase.* payloads never carry it ──────────────


def _has_available(value: Any) -> bool:
    return '"available"' in (value if isinstance(value, str) else json.dumps(value, default=str))


@pytest.mark.parametrize("mounted", [True, False, None])
async def test_an_event_payload_carries_no_available_whatever_the_mount_state(gate, mounted):
    gate.setattr(purchase_consent, "_WRITE_MOUNTED", mounted)
    ids = await _fixtures()
    await purchase_events.detect()
    rows = {r["rail_purchase_id"]: json.loads(r["payload"]) for r in await database.fetch_all(
        "SELECT p.rail_purchase_id, e.payload FROM agent_purchase_events e JOIN agent_purchases p ON p.id = e.purchase_id")}
    for name in GATED:
        payload = rows[ids[name]]
        assert payload["detail"]["buyer_step"] == {"kind": GATED[name], "consent_required": True,
                                                   "expires_at": payload["next_action"]["expires_at"]}
        assert not _has_available(payload)


async def _stored_with_available(ids) -> Dict[str, Any]:
    """A purchase.* payload as an earlier build stored it: gated, with `buyer_step.available`."""
    body = (await _request("GET", f"{DOOR}/{ids['R_approve']}")).json()
    assert body["detail"]["buyer_step"]["available"] is True and "url" not in body["next_action"]
    return body


async def test_a_stored_payload_with_available_is_handed_over_without_it(gate, monkeypatch):
    from services import agent_webhook_service, webhook_delivery_gate

    monkeypatch.setattr(webhook_delivery_gate, "delivery_enabled", lambda *a, **k: True)
    sent: List[Dict[str, Any]] = []

    async def _recorder(agent_id, *, event_type, payload, request_id=None, event_id=None):
        sent.append(payload)
        return {"status": "delivered", "delivery_id": "whd_x"}

    monkeypatch.setattr(agent_webhook_service, "emit_agent_webhook_event", _recorder)
    ids = await _fixtures()
    stored = await _stored_with_available(ids)
    parent = (await database.fetch_one("SELECT id FROM agent_purchases WHERE rail_purchase_id = :i",
                                       {"i": ids["R_approve"]}))["id"]
    import db.agent_purchase_events as events_db

    await events_db.record_event(purchase_id=parent, agent_id=AGENT, rail="reap", rail_state="awaiting_approval",
                                 unified_state="awaiting_buyer_authorization", event_type="purchase.action_required",
                                 payload=json.loads(json.dumps(stored, default=str)))
    await purchase_events.hand_over(worker="w_live")
    [payload] = sent
    assert not _has_available(payload) and payload["detail"]["buyer_step"]["consent_required"] is True
    # ... and with the gate off since, too
    gate.delenv(purchase_consent.GATE_ENV)
    assert not _has_available(await purchase_consent.gate_stored_payload(json.loads(json.dumps(stored, default=str)),
                                                                          agent_id=AGENT))


async def test_a_stored_delivery_with_available_is_retried_and_listed_without_it(gate, monkeypatch):
    from services import agent_webhook_service as svc

    ids = await _fixtures()
    gate.delenv(purchase_consent.GATE_ENV)
    uses = await _pre_gate_deliveries(ids, monkeypatch)
    gate.setenv(purchase_consent.GATE_ENV, "1")
    stored = await _stored_with_available(ids)
    envelope = {"id": "evt_consent_1", "type": "purchase.action_required", "created_at": "2026-11-01T00:00:00+00:00",
                "data": json.loads(json.dumps(stored, default=str))}
    await database.execute("UPDATE agent_webhook_deliveries SET payload = :p WHERE agent_id = :a",
                           {"p": json.dumps(envelope), "a": AGENT})
    await svc.retry_delivery(AGENT, uses["retry"])
    assert not _has_available(_CapturingHttp.bodies[0])
    listed = await svc.list_deliveries(AGENT, limit=50)
    stored_rows = [d for d in listed["deliveries"] if d["delivery_id"] != uses["retry"]]
    assert stored_rows and all(not _has_available(d["payload"]) for d in listed["deliveries"])


async def test_live_reads_still_carry_available(gate):
    ids = await _fixtures()
    for name in GATED:
        door = (await _request("GET", f"{DOOR}/{ids[name]}")).json()
        internal = (await _internal(ids[name])).json()
        assert door["detail"]["buyer_step"]["available"] is True
        assert internal["detail"]["buyer_step"]["available"] is True
        if name.startswith("R_"):
            assert (await _request("GET", f"{REAP}/{ids[name]}")).json()["buyer_step"]["available"] is True
    listed = (await _request("GET", f"{DOOR}?limit=50")).json()["purchases"]
    assert all(p["detail"]["buyer_step"]["available"] is True for p in listed if "buyer_step" in p["detail"])


def test_a_payload_without_live_fields_is_returned_as_the_same_object():
    payload = {"detail": {"buyer_step": {"kind": "approval", "consent_required": True}}}
    assert purchase_consent.without_live_fields(payload) is payload
    for other in ({}, {"detail": "x"}, None, "x"):
        assert purchase_consent.without_live_fields(other) is other


# ── the A2A shipping-address step is consent-gated too (the owner's decision, 11-20) ──────────

ADDRESS_FORM = {"email": EMAIL, "firstName": "Pat", "lastName": "Example", "phone": "+15125550100",
                "addressLine1": STREET, "addressLine2": "", "city": "Placeholder City", "region": "TX",
                "postalCode": "78701", "country": "US"}
COMPLETE_ADDRESS = {k: v for k, v in ADDRESS_FORM.items() if k != "email"}


@pytest.fixture
def capture(gate):
    """The gate (configured, write on) AND the three capture dials: the A2A rail waits for a missing contact."""
    from services.payment_orchestration import a2a_rail, a2a_rail_worker

    gate.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    gate.setenv(a2a_rail_worker.A2A_RAIL_TOKEN_STEP_ENABLED_ENV, "1")
    gate.setenv("A2A_SHIPPING_CAPTURE_ENABLED", "1")
    gate.setenv("PIVOTA_ENV", "staging")
    return gate


async def _waiting(**columns: Any) -> str:
    """An A2A purchase `opened` without its shipping address: it waits for the buyer's (capture on)."""
    rail_id = await _a2a("opened", **columns)
    await database.execute("UPDATE a2a_rail_purchases SET shipping_address = NULL WHERE id = :i", {"i": rail_id})
    await purchases.ensure_a2a_parent(rail_id, basis="backfill")
    return rail_id


async def _submit_address(rail_id: str, form: Optional[Dict[str, Any]] = None) -> httpx.Response:
    return await _request("POST", f"{INTERNAL}/{rail_id}/shipping-address", agent=False, json=form or ADDRESS_FORM,
                          headers={"X-Internal-Key": READ_KEY, "X-Agenpas-Agent-Id": AGENT})


async def _contact(rail_id: str) -> tuple:
    row = await database.fetch_one("SELECT buyer_email, shipping_address, updated_at FROM a2a_rail_purchases "
                                   "WHERE id = :i", {"i": rail_id})
    return tuple(row)


def test_capture_needs_the_consent_gate(capture):
    from services.payment_orchestration import a2a_shipping_address

    assert a2a_shipping_address.capture_enabled() is True
    capture.delenv(purchase_consent.GATE_ENV)
    assert a2a_shipping_address.capture_enabled() is False  # no address is ever asked for without the gate


async def test_with_the_gate_off_the_door_shows_no_form_and_no_step(monkeypatch):
    # Gate off: capture is off, so nothing asks for an address (and nothing is gated): no next_action at all.
    from services.payment_orchestration import a2a_rail, a2a_rail_worker

    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    monkeypatch.setenv(a2a_rail_worker.A2A_RAIL_TOKEN_STEP_ENABLED_ENV, "1")
    rail_id = await _waiting()
    body = (await _request("GET", f"{DOOR}/{rail_id}")).json()
    assert "shipping_address_required" not in body["detail"] and "buyer_step" not in body["detail"]
    assert "next_action" not in body


async def test_gate_on_no_form_then_the_consent_then_the_form_then_the_write(capture):
    capture.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    rail_id = await _waiting()
    door = (await _request("GET", f"{DOOR}/{rail_id}")).json()
    assert "shipping_address_required" not in door["detail"]
    assert door["detail"]["buyer_step"] == {"kind": "shipping_address", "expires_at": None,
                                            "consent_required": True, "available": True}
    assert door["next_action"] == {"kind": "shipping_address", "consent_required": True, "expires_at": None}
    assert "fields_missing" not in json.dumps(door)
    read = (await _internal(rail_id)).json()
    assert "fields_missing" not in json.dumps({k: v for k, v in read.items() if k != "consent"})
    consent = read["consent"]
    assert (consent["step"], consent["satisfied"], consent["available"]) == ("shipping_address", False, True)
    body = {"step": "shipping_address", "offer_id": consent["offer"]["id"], "issued_at": consent["offer"]["issued_at"],
            "terms_version": TERMS_V, "privacy_version": PRIVACY_V}
    posted = await _post(rail_id, body)
    assert posted.status_code == 201, posted.text
    assert (posted.json()["consent"]["step"], posted.json()["consent"]["approval_epoch"]) == ("shipping_address", 0)
    door = (await _request("GET", f"{DOOR}/{rail_id}")).json()
    assert door["next_action"]["kind"] == "shipping_address" and door["next_action"]["fields_missing"]
    assert "consent_required" not in door["next_action"] and "buyer_step" not in door["detail"]
    assert (await _internal(rail_id)).json()["consent"]["satisfied"] is True
    written = await _submit_address(rail_id)
    assert written.status_code == 200, written.text
    row = await _contact(rail_id)
    assert row[0] == EMAIL and row[1] is not None


async def test_the_address_write_before_the_consent_is_409_and_writes_nothing(capture):
    rail_id = await _waiting()
    before = await _contact(rail_id)
    resp = await _submit_address(rail_id)
    # The route answers {"error": "consent_required"}; ErrorHandlerMiddleware re-wraps a 409 (read detail.error).
    assert (resp.status_code, resp.json()["detail"]) == (409, {"error": "consent_required"})
    assert await _contact(rail_id) == before
    # A consent for another step (or another agent's) does not open the form.
    await consents_db.record(rail="a2a", rail_purchase_id=rail_id, agent_id=AGENT, step="card_binding",
                             approval_epoch=0, terms_version=TERMS_V, privacy_version=PRIVACY_V, terms_url=TERMS_URL,
                             privacy_url=PRIVACY_URL, offer_issued_at=datetime.now(timezone.utc))
    await consents_db.record(rail="a2a", rail_purchase_id=rail_id, agent_id="agent_other", step="shipping_address",
                             approval_epoch=0, terms_version=TERMS_V, privacy_version=PRIVACY_V, terms_url=TERMS_URL,
                             privacy_url=PRIVACY_URL, offer_issued_at=datetime.now(timezone.utc))
    assert (await _submit_address(rail_id)).status_code == 409
    assert "shipping_address_required" not in (await _request("GET", f"{DOOR}/{rail_id}")).json()["detail"]


#: Every dial capture needs (a2a_shipping_address.capture_enabled), as (name, how it is turned off).
CAPTURE_DIALS_OFF = {
    "gate": (purchase_consent.GATE_ENV, None),
    "capture_dial": ("A2A_SHIPPING_CAPTURE_ENABLED", "0"),
    "checkout_step": ("A2A_RAIL_CHECKOUT_STEP_ENABLED", "0"),
    "token_step": ("A2A_RAIL_TOKEN_STEP_ENABLED", "0"),
    "consent_write": (purchase_consent.WRITE_ENABLED_ENV, "0"),
    "consent_key": (purchase_consent.CONSENT_KEY_ENV, None),
    "terms_config": (purchase_consent.TERMS_URL_ENV, None),
    "read_dial": (internal_routes.AGENPAS_INTERNAL_READ_ENABLED_ENV, "0"),
}


def _dial_off(mp, dial: str) -> None:
    name, value = CAPTURE_DIALS_OFF[dial]
    if value is None:
        mp.delenv(name, raising=False)
    else:
        mp.setenv(name, value)


async def _parked(**columns: Any) -> str:
    """A purchase the worker parked for its contact (capture on), with the buyer's consent to the step given."""
    deadline = datetime.now(timezone.utc) + timedelta(minutes=20)
    rail_id = await _waiting(last_error_code="shipping_address_required", buyer_action_expires_at=deadline, **columns)
    await _consent({"x": rail_id}, "x", step="shipping_address", epoch=0)
    return rail_id


def test_each_dial_capture_needs_turns_it_off(capture):
    from services.payment_orchestration import a2a_shipping_address

    assert sorted(CAPTURE_DIALS_OFF) == sorted(
        ["gate", "capture_dial", "checkout_step", "token_step", "consent_write", "consent_key", "terms_config",
         "read_dial"])
    for dial in CAPTURE_DIALS_OFF:
        with pytest.MonkeyPatch.context() as mp:
            assert a2a_shipping_address.capture_enabled() is True
            _dial_off(mp, dial)
            assert a2a_shipping_address.capture_enabled() is False, dial
    # The same answer in every process: whether THIS process mounted the consent write's router (only web
    # does) is not part of it, so the worker and web agree on every row.
    capture.setattr(purchase_consent, "_WRITE_MOUNTED", False)
    assert purchase_consent.write_ready() is False and a2a_shipping_address.capture_enabled() is True
    # Default off: the capture dial unset is off.
    capture.delenv("A2A_SHIPPING_CAPTURE_ENABLED")
    assert a2a_shipping_address.capture_enabled() is False


@pytest.mark.parametrize("dial", sorted(CAPTURE_DIALS_OFF))
async def test_a_dial_turned_off_while_a_purchase_is_parked_refuses_the_write_and_writes_nothing(capture, dial):
    rail_id = await _parked()
    assert (await _submit_address(rail_id, {"email": EMAIL})).status_code == 422  # on: the handler reads the form
    before, consents = await _contact(rail_id), await _rows()
    _dial_off(capture, dial)
    resp = await _submit_address(rail_id)
    if dial == "read_dial":
        # The write's router is the read's: dark, exactly a path the app does not have (before the handler).
        assert resp.status_code == 404
    else:
        # Re-wrapped by ErrorHandlerMiddleware like every 409 here (the gateway reads detail.error).
        assert (resp.status_code, resp.json()["detail"]) == (409, {"error": "shipping_address_not_collected"})
        assert resp.json()["error"]["code"] == "CONFLICT"
    assert await _contact(rail_id) == before and await _rows() == consents


async def test_the_consent_check_runs_even_were_capture_on_with_the_gate_off(capture, monkeypatch):
    # Unreachable today (capture needs the gate), pinned anyway: the write never skips the consent read when
    # the gate is off. The snapshot is then LOOKUP, which `satisfied` never counts.
    from services.payment_orchestration import a2a_shipping_address

    rail_id = await _parked()
    capture.delenv(purchase_consent.GATE_ENV)
    monkeypatch.setattr(a2a_shipping_address, "capture_enabled", lambda: True)
    before = await _contact(rail_id)
    resp = await _submit_address(rail_id)
    assert (resp.status_code, resp.json()["detail"]) == (409, {"error": "consent_required"})
    assert await _contact(rail_id) == before


async def test_the_write_refuses_before_the_body_is_read_at_all(capture, monkeypatch):
    from starlette.requests import Request

    reads: List[int] = []
    real = Request.json

    async def _counting(self):
        reads.append(1)
        return await real(self)

    monkeypatch.setattr(Request, "json", _counting)
    rail_id = await _waiting()  # no consent yet
    assert (await _submit_address(rail_id)).status_code == 409 and reads == []
    with pytest.MonkeyPatch.context() as mp:
        _dial_off(mp, "capture_dial")
        await _consent({"x": rail_id}, "x", step="shipping_address", epoch=0)
        assert (await _submit_address(rail_id)).status_code == 409 and reads == []
    assert (await _submit_address(rail_id)).status_code == 200 and reads == [1]


#: Row shapes of an `opened` A2A purchase, and whether it waits for its contact (THE rule, for the read and the
#: consent POST alike: a2a_shipping_address.awaits_contact).
_PAST = datetime(2026, 1, 1, tzinfo=timezone.utc)
_FUTURE = datetime.now(timezone.utc) + timedelta(days=30)
WAIT_SHAPES = {
    "null_address": (dict(shipping_address=None), True),
    "incomplete_address": (dict(shipping_address=json.dumps({"addressLine1": STREET, "city": "Placeholder City"})),
                           True),
    "complete_address_no_email": (dict(shipping_address=json.dumps(COMPLETE_ADDRESS), buyer_email=None), True),
    "complete": (dict(shipping_address=json.dumps(COMPLETE_ADDRESS)), False),
    "purged": (dict(shipping_address=None, contact_purged_at=_PAST), False),
    "deadline_passed": (dict(shipping_address=None, buyer_action_expires_at=_PAST), False),
    "deadline_ahead": (dict(shipping_address=None, buyer_action_expires_at=_FUTURE), True),
    "not_opened": (dict(state="quoting", shipping_address=None), False),
}


@pytest.mark.parametrize("shape", sorted(WAIT_SHAPES))
async def test_the_read_and_the_consent_post_judge_waiting_by_one_rule(capture, shape):
    from services.payment_orchestration import a2a_shipping_address

    capture.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    columns, waits = dict(WAIT_SHAPES[shape][0]), WAIT_SHAPES[shape][1]
    rail_id = await _a2a(columns.pop("state", "opened"), **columns)
    await purchases.ensure_a2a_parent(rail_id, basis="backfill")
    row = await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id = :i", {"i": rail_id})
    assert a2a_shipping_address.awaits_contact(dict(row)) is waits
    consent = (await _internal(rail_id)).json().get("consent") or {}
    assert (consent.get("step") == "shipping_address") is waits
    resp = await _post(rail_id, _offer(rail_id, "shipping_address"))
    if waits:
        assert consent["available"] is True and resp.status_code == 201, resp.text
    else:
        assert (resp.status_code, resp.json()["detail"]) == (409, {"error": "consent_stale"})
        assert await _rows() == []


async def test_a_consent_read_that_fails_keeps_the_form_and_the_write_closed(capture, monkeypatch):
    rail_id = await _waiting()
    await _consent({"x": rail_id}, "x", step="shipping_address", epoch=0)

    async def _broken(*a, **k):
        raise RuntimeError("consent table unreadable")

    monkeypatch.setattr(consents_db, "consents_for", _broken)
    before = await _contact(rail_id)
    resp = await _submit_address(rail_id)
    assert resp.status_code == 503 and await _contact(rail_id) == before
    door = (await _request("GET", f"{DOOR}/{rail_id}")).json()
    assert "shipping_address_required" not in door["detail"] and door["next_action"]["consent_required"] is True


async def test_the_consent_post_takes_the_shipping_step_only_while_an_a2a_purchase_waits(capture):
    capture.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    waiting = await _waiting()
    complete = await _a2a("opened", shipping_address=json.dumps(COMPLETE_ADDRESS))  # nothing to ask
    reap = await _reap("R_x", "resolving")
    assert (await _post(waiting, _offer(waiting, "shipping_address"))).status_code == 201
    for rail_id in (complete, reap):
        resp = await _post(rail_id, _offer(rail_id, "shipping_address"))
        assert (resp.status_code, resp.json()["detail"]) == (409, {"error": "consent_stale"}), rail_id
    # Reap's read offers no shipping step.
    assert ((await _internal(reap)).json().get("consent") or {}).get("step") != "shipping_address"
    rows = await _rows()
    assert [(r["rail_purchase_id"], r["step"], r["approval_epoch"]) for r in rows] == [(waiting, "shipping_address", 0)]


async def test_a_version_bump_does_not_ask_again_within_the_step(capture):
    rail_id = await _waiting()
    await _consent({"x": rail_id}, "x", step="shipping_address", epoch=0)
    capture.setenv(purchase_consent.TERMS_VERSION_ENV, "terms-2026-12")
    door = (await _request("GET", f"{DOOR}/{rail_id}")).json()
    assert door["next_action"]["fields_missing"] and (await _submit_address(rail_id)).status_code == 200


async def test_a_stored_payload_that_still_carries_the_form_is_withheld_when_resent_or_listed(capture, monkeypatch):
    from services import agent_webhook_service as svc

    rail_id = await _waiting()
    # The form as a payload carried it BEFORE the gate went on (built with the consent in place, then the
    # consent read finds none for it: a pre-gate event).
    await _consent({"x": rail_id}, "x", step="shipping_address", epoch=0)
    body = (await _request("GET", f"{DOOR}/{rail_id}")).json()
    assert body["next_action"]["fields_missing"] and body["detail"]["shipping_address_required"]

    async def _none(*a, **k):
        return frozenset()

    monkeypatch.setattr(consents_db, "consents_for", _none)
    gated = await purchase_consent.gate_stored_payload(body, agent_id=AGENT)
    assert gated is not body and "fields_missing" not in json.dumps(gated)
    assert "shipping_address_required" not in gated["detail"]
    assert gated["next_action"] == {"kind": "shipping_address", "expires_at": None, "consent_required": True}
    assert gated["detail"]["buyer_step"] == {"kind": "shipping_address", "expires_at": None, "consent_required": True}
    # The deliveries list and a retry take the same path.
    envelope = {"id": "evt_ship_1", "type": "purchase.action_required", "created_at": "2026-11-01T00:00:00+00:00",
                "data": body}
    await svc.ensure_agent_webhook_tables()
    await database.execute(
        "INSERT INTO agent_webhook_deliveries (delivery_id, agent_id, event_id, event_type, status, attempt_count, "
        "next_retry_at, destination_url, payload, request_headers) VALUES ('whd_ship_1', :a, 'evt_ship_1', "
        "'purchase.action_required', 'retrying', 1, '2999-01-01 00:00:00', 'https://hooks.example/ship', :p, '{}')",
        {"a": AGENT, "p": json.dumps(envelope)})

    async def _summary(*a, **k):
        return {}

    monkeypatch.setattr(svc, "get_delivery_summary", _summary)
    listed = await svc.list_deliveries(AGENT, limit=50)
    text = json.dumps(listed["deliveries"], default=str)
    assert "fields_missing" not in text and "shipping_address_required" not in text
    from services import webhook_delivery_gate

    async def _config(*a, **k):
        return {"destination_url": "https://hooks.example/ship", "signing_secret": "whsec_test", "enabled": True,
                "subscribed_events": ["purchase.action_required"]}

    monkeypatch.setattr(svc, "_get_or_create_raw_config", _config)
    monkeypatch.setattr(svc, "_delivery_client_options", lambda *a, **k: {})
    monkeypatch.setattr(svc.httpx, "AsyncClient", _CapturingHttp)
    monkeypatch.setattr(webhook_delivery_gate, "delivery_enabled", lambda *a, **k: True)
    _CapturingHttp.bodies = []
    assert (await svc.retry_delivery(AGENT, "whd_ship_1"))["status"] == "delivered"
    [sent] = _CapturingHttp.bodies
    assert "fields_missing" not in sent and json.loads(sent)["data"]["next_action"]["consent_required"] is True


async def test_a_live_gated_shipping_body_frozen_into_an_event_drops_available(capture):
    rail_id = await _waiting()
    body = (await _request("GET", f"{DOOR}/{rail_id}")).json()
    assert body["detail"]["buyer_step"]["available"] is True
    frozen = purchase_consent.without_live_fields(body)
    assert "available" not in frozen["detail"]["buyer_step"] and frozen["detail"]["buyer_step"]["kind"] == "shipping_address"


async def test_with_the_gate_off_a_stored_form_payload_is_the_same_object():
    payload = {"state": "routing", "rail": "a2a", "rail_purchase_id": "ap_" + "1" * 24,
               "next_action": {"kind": "shipping_address", "fields_missing": ["email"]},
               "detail": {"shipping_address_required": {"fields_missing": ["email"]}}}
    assert await purchase_consent.gate_stored_payload(payload, agent_id=AGENT) is payload


def test_the_shipping_step_is_a2a_only_epoch_0_and_never_the_3ds_page():
    assert purchase_consent.approval_epoch("a2a", "shipping_address") == 0
    assert purchase_consent.step_for("a2a", "opened", awaits_contact=True) == "shipping_address"
    assert purchase_consent.step_for("a2a", "opened") is None
    assert purchase_consent.step_for("reap", "resolving", awaits_contact=True) is None
    assert purchase_consent.step_for("a2a", "placing", awaits_contact=True) is None  # 3DS stays ungated
    assert purchase_consent.view_step("reap", "routing", {"shipping_address_required": {"fields_missing": ["x"]}}) is None


async def test_a_purchase_whose_contact_was_purged_offers_no_shipping_step(capture):
    rail_id = await _waiting(contact_purged_at=FIXED)
    resp = await _post(rail_id, _offer(rail_id, "shipping_address"))
    assert (resp.status_code, resp.json()["detail"]) == (409, {"error": "consent_stale"})
    assert await _rows() == []


@pytest.mark.parametrize("state", ["no_consent", "consented", "other_step_only", "other_agent_only", "read_fails"])
async def test_the_read_and_the_address_write_agree_on_the_consent_for_every_row_state(capture, monkeypatch, state):
    # One rule (purchase_consent.snapshot + satisfied) for both: the read shows the form exactly when the write
    # takes it, so the buyer is never shown a form the write then refuses (or the reverse).
    rail_id = await _waiting()
    now = datetime.now(timezone.utc)
    common = dict(terms_version=TERMS_V, privacy_version=PRIVACY_V, terms_url=TERMS_URL, privacy_url=PRIVACY_URL,
                  offer_issued_at=now, rail="a2a", rail_purchase_id=rail_id)
    if state == "consented":
        await consents_db.record(agent_id=AGENT, step="shipping_address", approval_epoch=0, **common)
    elif state == "other_step_only":
        await consents_db.record(agent_id=AGENT, step="card_binding", approval_epoch=0, **common)
    elif state == "other_agent_only":
        await consents_db.record(agent_id="agent_other", step="shipping_address", approval_epoch=0, **common)
    elif state == "read_fails":
        async def _broken(*a, **k):
            raise RuntimeError("consent table unreadable")

        monkeypatch.setattr(consents_db, "consents_for", _broken)
    shown = []
    for read in (await _request("GET", f"{DOOR}/{rail_id}"), await _internal(rail_id)):
        detail = read.json()["detail"]
        shown.append(isinstance(detail.get("shipping_address_required"), dict))
    assert shown[0] == shown[1]
    written = await _submit_address(rail_id)
    expected = {"consented": 200, "read_fails": 503}.get(state, 409)
    assert written.status_code == expected, written.text
    if expected == 409:
        assert written.json()["detail"] == {"error": "consent_required"}
    assert shown[0] is (written.status_code == 200)  # the form is shown exactly when the write takes it


# ── the A2A card step before its page exists (a2a_ledger.card_consent_waits) ─────────────────────


async def _pageless() -> str:
    """An A2A purchase that waits for the card step's consent: no page was ever asked for."""
    rail_id = await _a2a("needs_payment_method", last_error_code=a2a_ledger.CARD_CONSENT_REQUIRED,
                         buyer_action_expires_at=datetime.now(timezone.utc) + timedelta(seconds=900))
    await database.execute(
        "UPDATE a2a_rail_purchases SET buyer_action_kind = NULL, buyer_action_url = NULL, next_poll_at = :d WHERE id = :i",
        {"d": datetime.now(timezone.utc) + timedelta(seconds=900), "i": rail_id})
    await purchases.ensure_a2a_parent(rail_id, basis="backfill")
    return rail_id


async def _due_in(rail_id: str) -> float:
    row = await a2a_ledger.get_purchase_internal(rail_id)
    return (row["next_poll_at"].replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds()


async def test_the_card_steps_consent_is_taken_before_a_page_and_makes_the_waiting_row_due(gate):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    rail_id = await _pageless()
    read = (await _internal(rail_id)).json()
    assert (read["consent"]["step"], read["consent"]["satisfied"], read["consent"]["available"]) == ("card_binding", False, True)
    assert read["next_action"]["kind"] == "card_binding" and read["next_action"]["consent_required"] is True
    assert "url" not in read["next_action"] and "hosted_url" not in read["detail"]
    for text in (json.dumps(read), (await _request("GET", f"{DOOR}/{rail_id}")).text):
        assert EMAIL not in text and STREET not in text
    assert await _due_in(rail_id) > 600
    assert (await _post(rail_id, _offer(rail_id, "card_binding"))).status_code == 201
    assert await _due_in(rail_id) <= 1
    door = (await _request("GET", f"{DOOR}/{rail_id}")).json()
    assert "next_action" not in door and "buyer_step" not in door["detail"]
    for body in (door, (await _internal(rail_id)).json()):
        assert "card_consent_required" not in body["detail"]
    gate.delenv(purchase_consent.GATE_ENV)
    rail_id = await _pageless()
    assert "card_consent_required" not in (await _request("GET", f"{DOOR}/{rail_id}")).json()["detail"]


async def test_a_repeated_card_consent_is_one_row_and_never_hurries_a_backing_off_purchase(gate):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    rail_id = await _pageless()
    body = _offer(rail_id, "card_binding")
    assert (await _post(rail_id, body)).status_code == 201
    for code, due in (("card_consent_required", True), ("card_consent_required:0:rail_refused:http_error:429", False)):
        await database.execute("UPDATE a2a_rail_purchases SET next_poll_at = :d, last_error_code = :c WHERE id = :i",
                               {"d": datetime.now(timezone.utc) + timedelta(seconds=900), "c": code, "i": rail_id})
        assert (await _post(rail_id, body)).status_code == 200
        assert (await _due_in(rail_id) <= 1) is due
    assert len(await _rows()) == 1


async def test_the_consent_and_the_waits_deadline_land_together(gate, monkeypatch):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    rail_id = await _pageless()
    await database.execute("UPDATE a2a_rail_purchases SET buyer_action_expires_at = :d WHERE id = :i",
                           {"d": datetime.now(timezone.utc) + timedelta(seconds=3), "i": rail_id})
    inside = []
    real = a2a_ledger.accept_card_consent

    async def _spy(purchase_id, agent_id, accepted_at):
        inside.append((purchase_id, agent_id, accepted_at, len(await _rows())))
        return await real(purchase_id, agent_id, accepted_at)
    monkeypatch.setattr(a2a_ledger, "accept_card_consent", _spy)
    assert (await _post(rail_id, _offer(rail_id, "card_binding"))).status_code == 201
    [(pid, agent, accepted_at, rows)] = inside
    assert (pid, agent, rows) == (rail_id, AGENT, 1)
    row = await a2a_ledger.get_purchase_internal(rail_id)
    left = (row["buyer_action_expires_at"].replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds()
    assert 590 <= left <= 601


async def test_with_the_gate_off_the_card_steps_consent_is_written_as_it_always_was(gate, monkeypatch):
    """No transaction, no hold, no acceptance, no lock bound: the two statements of the consent, and nothing else of the rail's."""
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    rail_id = await _pageless()
    gate.setenv(purchase_consent.GATE_ENV, "")

    class NoTransaction:
        def transaction(self, *a, **k):
            raise AssertionError("a transaction with the gate off")
    monkeypatch.setattr(internal_routes, "database", NoTransaction())

    async def never(*a, **k):
        raise AssertionError("not with the gate off")
    for name in ("hold_card_consent_wait", "accept_card_consent", "bound_lock_waits"):
        monkeypatch.setattr(a2a_ledger, name, never)
    before = await a2a_ledger.get_purchase_internal(rail_id)
    body = _offer(rail_id, "card_binding")
    assert [(await _post(rail_id, body)).status_code for _ in range(2)] == [201, 200]
    assert len(await _rows()) == 1 and await a2a_ledger.get_purchase_internal(rail_id) == before

    async def busy(**k):
        raise LockTimeout()
    monkeypatch.setattr(consents_db, "record", busy)
    answer = await _post(rail_id, body)
    assert answer.status_code == 503 and "retry-after" not in answer.headers


class LockTimeout(Exception):
    sqlstate = "55P03"


async def test_a_lock_not_had_in_time_records_nothing_and_says_when_to_try_again(gate, monkeypatch, caplog):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    rail_id = await _pageless()
    body, real, bounds = _offer(rail_id, "card_binding"), a2a_ledger.hold_card_consent_wait, []

    async def busy(*a, **k):
        raise LockTimeout(EMAIL)

    async def bound(ms):
        bounds.append(ms)
    monkeypatch.setattr(a2a_ledger, "bound_lock_waits", bound)
    monkeypatch.setattr(a2a_ledger, "hold_card_consent_wait", busy)
    before = await a2a_ledger.get_purchase_internal(rail_id)
    answer = await _post(rail_id, body)
    assert (answer.status_code, answer.headers["retry-after"]) == (503, "2") and "temporarily_unavailable" in answer.text
    assert await _rows() == [] and await a2a_ledger.get_purchase_internal(rail_id) == before and EMAIL not in caplog.text
    # The same from the consent's own insert (another POST for this purchase still open).
    monkeypatch.setattr(a2a_ledger, "hold_card_consent_wait", real)
    write = consents_db.record
    monkeypatch.setattr(consents_db, "record", busy)
    answer = await _post(rail_id, body)
    assert (answer.status_code, answer.headers["retry-after"]) == (503, "2") and await _rows() == []
    # Any other fault of the write: the 503 it always was. And the retry is one consent.
    monkeypatch.setattr(consents_db, "record", _fault)
    answer = await _post(rail_id, body)
    assert answer.status_code == 503 and "retry-after" not in answer.headers
    monkeypatch.setattr(consents_db, "record", write)
    assert [(await _post(rail_id, body)).status_code for _ in range(2)] == [201, 200] and len(await _rows()) == 1
    assert bounds == [internal_routes.CONSENT_LOCK_WAIT_MS] * 5 and internal_routes.CONSENT_LOCK_WAIT_MS == 2000


async def _fault(*a, **k):
    raise RuntimeError("db")


async def test_a_hold_that_fails_otherwise_never_loses_the_consent(gate, monkeypatch):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    rail_id = await _pageless()
    monkeypatch.setattr(a2a_ledger, "hold_card_consent_wait", _fault)
    assert (await _post(rail_id, _offer(rail_id, "card_binding"))).status_code == 201 and len(await _rows()) == 1


async def test_a_failed_acceptance_never_loses_the_consent(gate, monkeypatch, caplog):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    rail_id = await _pageless()

    async def _boom(*a, **k):
        await database.execute("UPDATE a2a_rail_purchases SET agent_id = 'changed' WHERE id = :i", {"i": rail_id})
        raise RuntimeError(EMAIL)

    monkeypatch.setattr(a2a_ledger, "accept_card_consent", _boom)
    assert (await _post(rail_id, _offer(rail_id, "card_binding"))).status_code == 201
    assert len(await _rows()) == 1 and EMAIL not in caplog.text
    row = await database.fetch_one("SELECT agent_id FROM a2a_rail_purchases WHERE id = :i", {"i": rail_id})
    assert row["agent_id"] == AGENT  # what the failed part wrote went back with its savepoint


async def test_a_consent_that_cannot_be_written_moves_nothing(gate, monkeypatch):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    rail_id = await _pageless()
    before = await a2a_ledger.get_purchase_internal(rail_id)

    async def _boom(**k):
        raise RuntimeError("db")
    monkeypatch.setattr(consents_db, "record", _boom)
    assert (await _post(rail_id, _offer(rail_id, "card_binding"))).status_code == 503
    assert await a2a_ledger.get_purchase_internal(rail_id) == before


async def test_only_the_a2a_card_step_tells_the_waiting_row(gate, monkeypatch):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    seen = []

    async def _spy(*a, **k):
        seen.append(a[:2])
        return False

    monkeypatch.setattr(a2a_ledger, "accept_card_consent", _spy)
    ids = await _fixtures()
    for name, step in GATED.items():
        assert (await _post(ids[name], _offer(ids[name], step))).status_code == 201
    assert seen == [(ids[n], AGENT) for n, s in GATED.items() if s == "card_binding" and ids[n].startswith("ap_")]


async def test_a_lapsed_wait_offers_nothing_more(gate):
    rail_id = await _pageless()
    await database.execute("UPDATE a2a_rail_purchases SET buyer_action_expires_at = :d WHERE id = :i",
                           {"d": datetime.now(timezone.utc) - timedelta(seconds=5), "i": rail_id})
    door = (await _request("GET", f"{DOOR}/{rail_id}")).json()
    assert "next_action" not in door


# ── the Shop Pay rail's sign-in (ADR-036, migration 317) ─────────────────────────────────────


async def _shop_pay_waiting(agent: str = AGENT) -> Dict[str, str]:
    """A Shop Pay purchase waiting for the buyer's Shop sign-in, and its parent."""
    import db.shop_pay_rail_ledger as sp_ledger

    row = await sp_ledger.create_purchase(
        agent_id=agent, agent_user_ref_hash=_owner(), merchant_domain="consent-sp.example",
        checkout_url="https://consent-sp.example/cart/1:1", market="US", currency="USD", our_price_minor=1800,
        product_name="Sample Lip Gloss", consent_version="v1")
    assert [r for r in await sp_ledger.claim_due_purchases("w-consent", limit=500) if r["id"] == row["id"]]
    await sp_ledger.transition_as_holder(row["id"], "w-consent", from_states=["opened"], to_state="awaiting_shop_login",
                                         buyer_action_kind="wallet_sign_in")
    await sp_ledger.release_claim(row["id"], "w-consent")
    parent = await purchases.ensure_shop_pay_parent(row["id"], basis="backfill")
    return {"id": row["id"], "parent": parent}


@pytest.fixture
def shop_pay_schema(monkeypatch):
    import db.shop_pay_rail_ledger as sp_ledger

    monkeypatch.setenv(sp_ledger.SHOP_PAY_RAIL_SCHEMA_ENABLED_ENV, "1")
    return monkeypatch


async def test_shop_pay_the_read_offers_the_sign_in_consent_and_the_write_records_it_once(gate, shop_pay_schema):
    gate.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    sp = await _shop_pay_waiting()
    consent = (await _internal(sp["id"])).json()["consent"]
    assert (consent["step"], consent["satisfied"], consent["available"]) == ("wallet_sign_in", False, True)
    body = {"step": "wallet_sign_in", "offer_id": consent["offer"]["id"], "issued_at": consent["offer"]["issued_at"],
            "terms_version": consent["terms_version"], "privacy_version": consent["privacy_version"]}
    # The gateway posts with the page's link id: the parent's pp_ id is normalised to the rail id.
    first = await _post(sp["parent"], body)
    assert first.status_code == 201, first.text
    assert first.json()["consent"]["step"] == "wallet_sign_in" and first.json()["consent"]["approval_epoch"] == 0
    again = await _post(sp["id"], body)
    assert again.status_code == 200 and again.json()["created"] is False
    [row] = [r for r in await _rows() if r["rail_purchase_id"] == sp["id"]]
    assert (row["rail"], row["step"], row["approval_epoch"], row["purchase_id"], row["rail_buyer_ref"]) == (
        "shop_pay", "wallet_sign_in", 0, sp["parent"], None)
    assert (await _internal(sp["id"])).json()["consent"]["satisfied"] is True
    # What the Shop Pay login route reads: the same snapshot, now satisfied.
    snap = await purchase_consent.snapshot(AGENT, [("shop_pay", sp["id"])])
    assert purchase_consent.satisfied(snap, "shop_pay", sp["id"], "wallet_sign_in")


async def test_shop_pay_the_write_heals_a_missing_parent(gate, shop_pay_schema):
    sp = await _shop_pay_waiting()
    await database.execute("DELETE FROM agent_purchases WHERE rail_purchase_id = :i", {"i": sp["id"]})
    answer = await _post(sp["id"], _offer(sp["id"], "wallet_sign_in"))
    assert answer.status_code == 201, answer.text
    parent = await database.fetch_one("SELECT id FROM agent_purchases WHERE rail_purchase_id = :i", {"i": sp["id"]})
    [row] = [r for r in await _rows() if r["rail_purchase_id"] == sp["id"]]
    assert parent is not None and parent["id"] != sp["parent"] and row["purchase_id"] == parent["id"]
    assert row["rail"] == "shop_pay"


async def test_shop_pay_a_consent_for_another_step_state_agent_or_with_the_table_flag_off_is_refused(gate, monkeypatch):
    import db.shop_pay_rail_ledger as sp_ledger

    monkeypatch.setenv(sp_ledger.SHOP_PAY_RAIL_SCHEMA_ENABLED_ENV, "1")
    sp = await _shop_pay_waiting()
    # Another step than the state's.
    assert (await _post(sp["id"], _offer(sp["id"], "card_binding"))).status_code == 409
    # Another agent: not this agent's purchase.
    assert (await _post(sp["id"], _offer(sp["id"], "wallet_sign_in", agent="agent_other"), agent="agent_other")).status_code == 404
    # Past the sign-in: no step.
    await database.execute("UPDATE shop_pay_purchases SET state = 'awaiting_pay', buyer_action_kind = 'pay_confirm' WHERE id = :i",
                           {"i": sp["id"]})
    stale = await _post(sp["id"], _offer(sp["id"], "wallet_sign_in"))
    assert stale.status_code == 409 and "consent_stale" in stale.text
    await database.execute("UPDATE shop_pay_purchases SET state = 'awaiting_shop_login', buyer_action_kind = 'wallet_sign_in' WHERE id = :i",
                           {"i": sp["id"]})
    # The rail's table flag off: there is no such purchase to consent for.
    monkeypatch.delenv(sp_ledger.SHOP_PAY_RAIL_SCHEMA_ENABLED_ENV)
    assert (await _post(sp["id"], _offer(sp["id"], "wallet_sign_in"))).status_code == 404
    assert not [r for r in await _rows() if r["rail_purchase_id"] == sp["id"]]


async def test_shop_pay_without_317s_lists_the_rail_is_offered_no_consent_and_a_write_is_refused(gate, shop_pay_schema):
    """Production before 317's kit (its boot never applies 317): the rail's table is there and its flag on, but the
    consent table does not admit the rail. The read offers no consent and the write is the unknown-purchase 404,
    nothing written; once 317 is in place the same purchase is offered its sign-in consent."""
    import db.agent_purchase_consents as consents_db

    shop_pay_schema.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    sp = await _shop_pay_waiting()
    ready = {"now": False}

    async def schema_ready():
        return ready["now"]

    shop_pay_schema.setattr(consents_db, "shop_pay_consents_schema_ready", schema_ready)
    consent = (await _internal(sp["id"])).json()["consent"]
    # The step is named, but there is no offer: the page says "not available right now" and never opens Shop.
    assert (consent["step"], consent["available"], "offer" in consent) == ("wallet_sign_in", False, False)
    assert (await _post(sp["id"], _offer(sp["id"], "wallet_sign_in"))).status_code == 404
    assert (await _post(sp["parent"], _offer(sp["parent"], "wallet_sign_in"))).status_code == 404
    assert not [r for r in await _rows() if r["rail_purchase_id"] == sp["id"]]
    ready["now"] = True
    assert (await _internal(sp["id"])).json()["consent"]["step"] == "wallet_sign_in"


def test_shop_pay_asks_only_the_sign_in_step_and_only_while_it_waits_for_the_login():
    import db.shop_pay_rail_ledger as sp_ledger

    for rail_state in sp_ledger.PURCHASE_STATES:
        expected = "wallet_sign_in" if rail_state == "awaiting_shop_login" else None
        assert purchase_consent.step_for("shop_pay", rail_state) == expected, rail_state
    assert purchase_consent.view_step("shop_pay", "needs_payment_method", {}) == "wallet_sign_in"
    for unified in ("routing", "locking", "awaiting_buyer_authorization", "placing", "completed"):
        assert purchase_consent.view_step("shop_pay", unified, {}) is None, unified
