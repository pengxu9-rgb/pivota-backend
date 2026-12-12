"""Merchant-scoped evidence for the AgenPaz rails. Reading a receipt never dispatches."""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Literal, Mapping, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from db.database import database

ITEM_SOURCE = "magento_guest_cart"
PROGRAMS = ("vic", "mastercard_agent_pay")


class MagentoCheckoutScope(BaseModel):
    """Only routing identifiers. A guest-cart mask or payment credential is never an input."""

    model_config = ConfigDict(extra="forbid")
    store_id: str = Field(min_length=1, max_length=128)
    store_view_code: str = Field(pattern=r"^[A-Za-z0-9_]{1,64}$")
    method: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    program: Literal["vic", "mastercard_agent_pay"]


def preflight_enabled() -> bool:
    return os.getenv("MAGENTO_PARTNER_PREFLIGHT_ENABLED", "").lower() in {"1", "true", "on"}


async def active_store(store_id: str) -> Optional[dict]:
    row = await database.fetch_one(
        """SELECT merchant_id, domain FROM merchant_stores
           WHERE store_id = :store_id AND platform = 'magento' AND status = 'active'""",
        {"store_id": store_id},
    )
    if not row or not urlsplit(row["domain"]).hostname:
        return None
    return {"merchant_id": row["merchant_id"], "domain": urlsplit(row["domain"]).hostname}


# These are limitations of the partner transports implemented today. Adding a new
# network needs a program-specific partner contract, even on a rail that accepts
# a card bearing that brand. A Magento mask is a guest API capability, not a link.
def transport_blocker(rail: str, program: str) -> str:
    if rail == "a2a" and program == "vic":
        return "magento_checkout_handoff_unavailable"
    return "partner_program_contract_unverified"


# Pick the newest receipt even when it failed or expired. Filtering positive rows
# before ranking would let an older success survive a failed retest or revocation.
_RECEIPTS = """
WITH ranked AS (
    SELECT e.payload_jsonb, e.evidence_level,
           (e.created_at <= CURRENT_TIMESTAMP AND e.expires_at > CURRENT_TIMESTAMP) AS is_current,
           ROW_NUMBER() OVER (
               PARTITION BY e.payload_jsonb ->> 'rail', e.payload_jsonb ->> 'program',
                            e.payload_jsonb ->> 'environment'
               ORDER BY e.created_at DESC, e.evidence_id DESC
           ) AS position
    FROM evidence_items e
    JOIN execution_routes r ON r.execution_route_id = e.execution_route_id
    WHERE r.merchant_id = :merchant_id AND r.normalized_domain = :domain
      AND r.route_kind = 'magento_partner_checkout' AND r.is_active = TRUE
      AND (r.expires_at IS NULL OR r.expires_at > CURRENT_TIMESTAMP)
      AND e.evidence_type = 'acceptance_signal'
      AND e.merchant_id = r.merchant_id
      AND e.payload_jsonb ->> 'store_id' = :store_id
      AND e.payload_jsonb ->> 'store_view_code' = :view
      AND e.payload_jsonb ->> 'market' = :market
      AND e.payload_jsonb ->> 'currency' = :currency
      AND e.payload_jsonb ->> 'method' = :method
)
SELECT payload_jsonb, evidence_level, is_current FROM ranked WHERE position = 1
"""


def _receipt_state(row: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
    if payload.get("outcome") != "passed":
        return "not_accepted"
    if row.get("evidence_level") != "tested":
        return "unverified"
    if not row.get("is_current"):
        return "not_current"
    mode = {"sandbox": "partner_sandbox", "production": "supervised_live"}.get(payload.get("environment"))
    if not mode or payload.get("verification_mode") != mode:
        return "unverified"
    # A partner certification receipt attests to the matching merchant/partner
    # order, charge and buyer approval. Never store order IDs or card data here.
    assertions = (
        "merchant_authorized", "partner_program_confirmed", "exact_variant",
        "approved_total_matches_charge", "merchant_order_reconciled",
        "merchant_is_payee", "partner_handled_payment",
    )
    if not all(payload.get(key) is True for key in assertions):
        return "unverified"
    return "verified"


async def acceptance_matrix(*, merchant_id: str, domain: str, store_id: str, view: str,
                            market: str, currency: str, method: str) -> list[dict]:
    rows = await database.fetch_all(_RECEIPTS, {
        "merchant_id": merchant_id, "domain": domain, "store_id": store_id,
        "view": view, "market": market, "currency": currency, "method": method,
    })
    states = {}
    for row in rows:
        payload = row["payload_jsonb"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        if isinstance(payload, dict):
            key = (payload.get("rail"), payload.get("program"), payload.get("environment"))
            if all(isinstance(v, str) for v in key):
                states[key] = _receipt_state(dict(row), payload)
    # Partner rails only: the Shop Pay rail has no partner agent, so no partner receipt can name it.
    from services.payment_orchestration.router import PARTNER_AGENT_RAILS
    return [
        {"rail": rail, "program": program,
         "sandbox": states.get((rail, program, "sandbox"), "unverified"),
         "production": states.get((rail, program, "production"), "unverified"),
         "dispatch_enabled": False, "transport_blocker": transport_blocker(rail, program)}
        for rail in PARTNER_AGENT_RAILS for program in PROGRAMS
    ]

async def checkout_refusals(scope: MagentoCheckoutScope, *, host: str, market: str,
                            currency: str, can_access: Callable[[str], bool]) -> dict[str, str]:
    store = await active_store(scope.store_id)
    if not store or store["domain"] != host or not can_access(store["merchant_id"]):
        return {}
    rows = await acceptance_matrix(**store, store_id=scope.store_id, view=scope.store_view_code,
                                   method=scope.method, market=market, currency=currency)
    return {
        row["rail"]: (row["transport_blocker"] if row["production"] == "verified"
                      else "merchant_program_acceptance_unverified")
        for row in rows if row["program"] == scope.program
    }
