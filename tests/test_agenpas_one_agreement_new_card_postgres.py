"""One agreement for a new card (`also` on the approval's consent) on Postgres, through the REAL route on an app of its own: both
records or neither, and posts at once are one of each. MUST NOT IMPORT `main` (the gate is one process).
"""

from __future__ import annotations

import asyncio
import contextvars

import pytest

from tests.test_a2a_rail_card_consent import AGENT, PRIVACY, TERMS, _db, _waiting, gate_on, ledger  # noqa: F401
from tests.test_a2a_rail_worker import token_step_on  # noqa: F401
from tests.test_agenpas_card_consent_post_postgres import KEY, pytestmark, route  # noqa: F401

CARDS = [{"id": "pm_newest", "network": "visa", "last4": "4242", "added_at": "2026-11-20T00:00:00Z"}]


@pytest.fixture
def picker(route):  # noqa: F811
    route.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    return route


async def _choosing():
    from db.database import database
    pid = await _waiting()
    await database.execute(
        "UPDATE a2a_rail_purchases SET state = 'quoting', card_options = :o, payment_method_id = 'pm_newest', "
        "last_error_code = 'card_choice_required', claimed_by = NULL, "
        "buyer_action_expires_at = clock_timestamp() + interval '30 minutes' WHERE id = :i",
        {"o": ledger.card_options_text(CARDS), "i": pid})
    return pid


async def _post(pid):
    from datetime import datetime, timedelta, timezone
    import httpx
    from fastapi import FastAPI
    from routes import agent_internal_commerce_purchases as internal
    from services.payment_orchestration import purchase_consent
    app = FastAPI()
    app.include_router(internal.consent_router)
    issued = purchase_consent.issued_at_text(datetime.now(timezone.utc) - timedelta(seconds=10))
    body = {"step": "approval", "also": "card_binding", "issued_at": issued, "terms_version": TERMS, "privacy_version": PRIVACY,
            "offer_id": purchase_consent.offer_id(purchase_consent.config(), agent_id=AGENT, rail="a2a", rail_purchase_id=pid,
                                                  step="approval", epoch=1, issued_at=issued)}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        return await http.post(f"/agent/internal/commerce/purchases/{pid}/consents", json=body,
                               headers={"X-Internal-Key": KEY, "X-Agenpas-Agent-Id": AGENT})


async def _steps(pid):
    from db.database import database
    rows = await database.fetch_all("SELECT step, approval_epoch FROM agent_purchase_consents WHERE rail_purchase_id = :i", {"i": pid})
    return sorted((r["step"], r["approval_epoch"]) for r in rows)


async def test_posts_at_once_are_one_of_each(picker):
    pid = await _choosing()
    tasks = [asyncio.create_task(_post(pid), context=contextvars.Context()) for _ in range(4)]
    answers = await asyncio.wait_for(asyncio.gather(*tasks), 20)
    assert sorted(a.status_code for a in answers) == [200, 200, 200, 201], [a.text for a in answers]
    assert await _steps(pid) == [("approval", 1), ("card_binding", 0)]


async def test_a_second_record_that_fails_leaves_neither(picker):
    from routes import agent_internal_commerce_purchases as internal
    pid = await _choosing()
    real = internal.consents_db.record

    async def failing(**kw):
        return await real(**({**kw, "agent_id": "x" * 5000} if kw["step"] == "card_binding" else kw))

    with picker.context() as m:
        m.setattr(internal.consents_db, "record", failing)
        assert (await _post(pid)).status_code == 503
    assert await _steps(pid) == []
