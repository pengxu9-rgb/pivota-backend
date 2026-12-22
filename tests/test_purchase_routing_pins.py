"""What POST /agent/v2/commerce/purchases decides, pinned AT THE ROUTE, not at `router.choose_rail` alone: the answer, the
rail that took the request, what the parent row says about the choice, and WHICH READS the decision made (a create the
filter cannot change must not pay for a read, and its timing must not tell).

The expected table was RECORDED from the code before a payment method could be stated, not derived from this one. A line
that changes is a change to live routing and needs its own decision.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

import db.a2a_rail_ledger as a2a_ledger
import db.shop_pay_rail_ledger as sp_ledger
from db.database import IS_POSTGRES, database
from services.payment_orchestration import agent_run_condition, router as rail_router
from tests.test_agent_commerce_purchase_create import (  # noqa: F401 - fixtures
    AGENT, BASE, SHOP, _db, _env, _no_network, body, client, stubs,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="routing is decided before any SQL that differs by dialect")

PREFERENCES = (None, "a2a", "reap", "shop_pay")
#: name -> (settings, body changes, {read: its answer}). Everything unsaid is the create tests' own armed setup.
SITUATIONS: Dict[str, Any] = {
    "all_on": ({}, {}, {}),
    "a2a_rail_off": ({"A2A_RAIL_ENABLED": "0"}, {}, {}),
    "a2a_create_off": ({"A2A_RAIL_CREATE_ENABLED": "0"}, {}, {}),
    "agent_not_on_the_pilot": ({"A2A_RAIL_PILOT_AGENT_IDS": "agent_other"}, {}, {}),
    "a2a_worker_stopped": ({}, {}, {"a2a_worker": False}),
    "contact_purge_stopped": ({}, {}, {"contact_purge": False}),
    "catalog_variant": ({}, {"item_source": "reap_variant"}, {}),
    "offer_code": ({}, {"offer_code": "SAVE10"}, {}),
    "merchant_not_proven": ({"A2A_RAIL_MERCHANTS": "other.example:US"}, {}, {}),
    "currency_not_the_market_s": ({}, {"expected_currency": "SGD"}, {}),
    "run_condition_met": ({"PARTNER_AGENT_RUN_CONDITION_RAILS": "a2a"}, {}, {"run_condition": True}),
    "run_condition_unmet": ({"PARTNER_AGENT_RUN_CONDITION_RAILS": "a2a"}, {}, {"run_condition": False}),
    "run_condition_agent_off_pilot": (
        {"PARTNER_AGENT_RUN_CONDITION_RAILS": "a2a", "A2A_RAIL_PILOT_AGENT_IDS": "agent_other"}, {}, {}),
    "run_condition_on_reap_only": ({"PARTNER_AGENT_RUN_CONDITION_RAILS": "reap"}, {}, {}),
    "shop_pay_on_worker_stopped": ({"SHOP_PAY": "1"}, {}, {"shop_pay_worker": False}),
    "door_off": ({"PAYMENT_ORCHESTRATOR_ENABLED": "0"}, {}, {}),
}


async def _decide(client, stubs, monkeypatch, situation: str, preference) -> List[Any]:  # noqa: F811
    settings, change, answers = SITUATIONS[situation]
    reads: List[str] = []
    for name, value in settings.items():
        if name == "SHOP_PAY":
            for env, on in ((rail_router.SHOP_PAY_RAIL_ENABLED_ENV, "1"), (rail_router.SHOP_PAY_RAIL_CREATE_ENABLED_ENV, "1"),
                            (rail_router.SHOP_PAY_RAIL_PILOT_AGENT_IDS_ENV, AGENT),
                            (rail_router.SHOP_PAY_RAIL_MERCHANTS_ENV, f"{SHOP}:US")):
                monkeypatch.setenv(env, on)
            monkeypatch.setattr(sp_ledger, "shop_pay_rail_schema_enabled", lambda: True)
        else:
            monkeypatch.setenv(name, value)

    def reading(name, default):
        async def read(*args, **kwargs):
            reads.append(name)
            return answers.get(name, default)
        return read

    monkeypatch.setattr(a2a_ledger, "worker_is_alive", reading("a2a_worker", True))
    monkeypatch.setattr(a2a_ledger, "contact_purge_is_alive", reading("contact_purge", True))
    monkeypatch.setattr(sp_ledger, "worker_is_alive", reading("shop_pay_worker", True))
    monkeypatch.setattr(agent_run_condition, "agent_may_run", reading("run_condition", True))
    request = body(**change, **({} if preference is None else {"payment_preference": {"rail": preference}}))
    resp = await client.post(BASE, request)
    answer = resp.json()
    if stubs.reap:
        taken, routing = "reap", stubs.reap_routing[-1]
    else:
        taken = answer.get("rail") if resp.status_code == 202 else None
        row = await database.fetch_one("SELECT routing_plan FROM agent_purchases") if taken else None
        plan = row["routing_plan"] if row else None
        routing = json.loads(plan) if isinstance(plan, str) else plan
    said = None if routing is None else [
        routing["basis"], routing.get("policy"), routing.get("market"), dict(sorted((routing.get("dropped") or {}).items()))]
    error = answer.get("error") if isinstance(answer.get("error"), str) else (
        None if resp.status_code == 202 else "dark" if resp.status_code == 404 else "refused")
    return [resp.status_code, error, taken, said, reads]


EXPECTED: Dict[str, List[Any]] = {
    "all_on-None": [202, None, 'a2a', ['orchestrator_selected_rail', 'env_v1', 'US', {'reap': 'a2a_preferred'}], ['a2a_worker', 'contact_purge']],
    "all_on-a2a": [202, None, 'a2a', ['buyer_selected_rail', 'env_v1', 'US', {'reap': 'not_selected'}], ['a2a_worker', 'contact_purge']],
    "all_on-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "all_on-shop_pay": [404, 'dark', None, None, []],
    "a2a_rail_off-None": [202, None, 'reap', ['orchestrator_selected_rail', 'env_v1', 'US', {'a2a': 'a2a_rail_disabled'}], []],
    "a2a_rail_off-a2a": [404, 'dark', None, None, []],
    "a2a_rail_off-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "a2a_rail_off-shop_pay": [404, 'dark', None, None, []],
    "a2a_create_off-None": [202, None, 'reap', ['orchestrator_selected_rail', 'env_v1', 'US', {'a2a': 'a2a_rail_disabled'}], []],
    "a2a_create_off-a2a": [404, 'dark', None, None, []],
    "a2a_create_off-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "a2a_create_off-shop_pay": [404, 'dark', None, None, []],
    "agent_not_on_the_pilot-None": [202, None, 'reap', ['orchestrator_selected_rail', 'env_v1', 'US', {'a2a': 'agent_not_in_pilot'}], []],
    "agent_not_on_the_pilot-a2a": [404, 'dark', None, None, []],
    "agent_not_on_the_pilot-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "agent_not_on_the_pilot-shop_pay": [404, 'dark', None, None, []],
    "a2a_worker_stopped-None": [202, None, 'reap', ['orchestrator_selected_rail', 'env_v1', 'US', {'a2a': 'a2a_worker_unavailable'}], ['a2a_worker']],
    "a2a_worker_stopped-a2a": [404, 'dark', None, None, ['a2a_worker']],
    "a2a_worker_stopped-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "a2a_worker_stopped-shop_pay": [404, 'dark', None, None, []],
    "contact_purge_stopped-None": [202, None, 'reap', ['orchestrator_selected_rail', 'env_v1', 'US', {'a2a': 'a2a_worker_unavailable'}], ['a2a_worker', 'contact_purge']],
    "contact_purge_stopped-a2a": [404, 'dark', None, None, ['a2a_worker', 'contact_purge']],
    "contact_purge_stopped-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "contact_purge_stopped-shop_pay": [404, 'dark', None, None, []],
    "catalog_variant-None": [202, None, 'reap', ['orchestrator_selected_rail', 'env_v1', 'US', {'a2a': 'item_source_unsupported'}], ['a2a_worker', 'contact_purge']],
    "catalog_variant-a2a": [404, 'dark', None, None, ['a2a_worker', 'contact_purge']],
    "catalog_variant-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "catalog_variant-shop_pay": [404, 'dark', None, None, []],
    "offer_code-None": [202, None, 'reap', ['orchestrator_selected_rail', 'env_v1', 'US', {'a2a': 'offer_code_unsupported'}], ['a2a_worker', 'contact_purge']],
    "offer_code-a2a": [404, 'dark', None, None, ['a2a_worker', 'contact_purge']],
    "offer_code-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "offer_code-shop_pay": [404, 'dark', None, None, []],
    "merchant_not_proven-None": [202, None, 'reap', ['orchestrator_selected_rail', 'env_v1', 'US', {'a2a': 'merchant_not_proven'}], ['a2a_worker', 'contact_purge']],
    "merchant_not_proven-a2a": [404, 'dark', None, None, ['a2a_worker', 'contact_purge']],
    "merchant_not_proven-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "merchant_not_proven-shop_pay": [404, 'dark', None, None, []],
    "currency_not_the_market_s-None": [202, None, 'reap', ['orchestrator_selected_rail', 'env_v1', 'US', {'a2a': 'currency_unsupported'}], ['a2a_worker', 'contact_purge']],
    "currency_not_the_market_s-a2a": [404, 'dark', None, None, ['a2a_worker', 'contact_purge']],
    "currency_not_the_market_s-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "currency_not_the_market_s-shop_pay": [404, 'dark', None, None, []],
    "run_condition_met-None": [202, None, 'a2a', ['orchestrator_selected_rail', 'env_v2', 'US', {'reap': 'a2a_preferred'}], ['a2a_worker', 'contact_purge', 'run_condition']],
    "run_condition_met-a2a": [202, None, 'a2a', ['buyer_selected_rail', 'env_v2', 'US', {'reap': 'not_selected'}], ['a2a_worker', 'contact_purge', 'run_condition']],
    "run_condition_met-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v2', 'US', {'a2a': 'not_selected'}], []],
    "run_condition_met-shop_pay": [404, 'dark', None, None, []],
    "run_condition_unmet-None": [202, None, 'reap', ['orchestrator_selected_rail', 'env_v2', 'US', {'a2a': 'agent_run_condition_unmet'}], ['a2a_worker', 'contact_purge', 'run_condition']],
    "run_condition_unmet-a2a": [404, 'dark', None, None, ['a2a_worker', 'contact_purge', 'run_condition']],
    "run_condition_unmet-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v2', 'US', {'a2a': 'not_selected'}], []],
    "run_condition_unmet-shop_pay": [404, 'dark', None, None, []],
    "run_condition_agent_off_pilot-None": [202, None, 'reap', ['orchestrator_selected_rail', 'env_v2', 'US', {'a2a': 'agent_not_in_pilot'}], []],
    "run_condition_agent_off_pilot-a2a": [404, 'dark', None, None, []],
    "run_condition_agent_off_pilot-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v2', 'US', {'a2a': 'not_selected'}], []],
    "run_condition_agent_off_pilot-shop_pay": [404, 'dark', None, None, []],
    "run_condition_on_reap_only-None": [202, None, 'a2a', ['orchestrator_selected_rail', 'env_v1', 'US', {'reap': 'a2a_preferred'}], ['a2a_worker', 'contact_purge']],
    "run_condition_on_reap_only-a2a": [202, None, 'a2a', ['buyer_selected_rail', 'env_v1', 'US', {'reap': 'not_selected'}], ['a2a_worker', 'contact_purge']],
    "run_condition_on_reap_only-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "run_condition_on_reap_only-shop_pay": [404, 'dark', None, None, []],
    "shop_pay_on_worker_stopped-None": [202, None, 'a2a', ['orchestrator_selected_rail', 'env_v1', 'US', {'reap': 'a2a_preferred'}], ['a2a_worker', 'contact_purge']],
    "shop_pay_on_worker_stopped-a2a": [202, None, 'a2a', ['buyer_selected_rail', 'env_v1', 'US', {'reap': 'not_selected'}], ['a2a_worker', 'contact_purge']],
    "shop_pay_on_worker_stopped-reap": [202, None, 'reap', ['buyer_selected_rail', 'env_v1', 'US', {'a2a': 'not_selected'}], []],
    "shop_pay_on_worker_stopped-shop_pay": [404, 'dark', None, None, ['shop_pay_worker']],
    "door_off-None": [404, 'dark', None, None, []],
    "door_off-a2a": [404, 'dark', None, None, []],
    "door_off-reap": [404, 'dark', None, None, []],
    "door_off-shop_pay": [404, 'dark', None, None, []],
}


CASES = [(s, p) for s in SITUATIONS for p in PREFERENCES]


@pytest.mark.parametrize("situation, preference", CASES, ids=[f"{s}-{p}" for s, p in CASES])
async def test_the_door_decides_as_before(client, stubs, monkeypatch, situation, preference):  # noqa: F811
    decided = await _decide(client, stubs, monkeypatch, situation, preference)
    assert decided == EXPECTED[f"{situation}-{preference}"]
