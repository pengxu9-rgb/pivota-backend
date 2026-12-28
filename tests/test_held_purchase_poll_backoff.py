"""Offline unit tests for HELD_PURCHASE_POLL_AFTER_SECONDS backoff on held purchase views."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from db import agent_purchase_ledger as parents
from services.payment_orchestration import (
    a2a_purchase_view,
    purchase_reconciliation as recon,
    purchase_view,
)


_NOW = datetime(2026, 12, 28, 6, 0, 0, tzinfo=timezone.utc)
_FUTURE = _NOW + timedelta(minutes=30)


def _held_a2a_row(state: str = "paying", **overrides):
    row = {
        "id": "ap_held_1",
        "state": state,
        "merchant_domain": "shop.example.com",
        "product_key": "pk_1",
        "product_name": "Widget",
        "variant_title": "Standard",
        "quantity": 1,
        "currency": "USD",
        "our_price_minor": 1000,
        "quoted_total_minor": 1200,
        "final_total_minor": None,
        "shipping_minor": None,
        "tax_minor": None,
        "last_error_code": "pending_write_unreconcilable",
        "pending_write": "checkout.relay#paid",
        "buyer_action_kind": "authenticate",
        "buyer_action_url": "https://pay.example.com/auth",
        "buyer_action_expires_at": _FUTURE,
        "created_at": _NOW - timedelta(minutes=5),
        "updated_at": _NOW - timedelta(minutes=1),
        "terminal_at": None,
    }
    row.update(overrides)
    return row


def _reap_body(state: str = "awaiting_approval", poll_after: int | None = 15):
    return {
        "id": "rp_held_1",
        "state": state,
        "poll_after_seconds": poll_after,
        "hosted_url": "https://reap.example.com/approve",
        "hosted_url_expires_at": "2026-12-28T06:30:00Z",
        "approval_deadline": "2026-12-28T06:30:00Z",
        "contact_reentry_required": True,
        "checkout_dispatch_state": "none",
    }


def _unified_parent(rail: str, rail_purchase_id: str):
    return {
        "id": f"pp_{rail}_1",
        "rail": rail,
        "executor": rail,
        "rail_purchase_id": rail_purchase_id,
        "created_at": "2026-12-28T05:55:00Z",
    }


@pytest.mark.parametrize("raw", [None, "", "   ", "0", "off", "OFF", "false", "no"])
def test_disabled_values_return_none_and_keep_poll_after_unchanged(monkeypatch, raw):
    if raw is None:
        monkeypatch.delenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, raising=False)
    else:
        monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, raw)
    assert recon.held_poll_after_seconds() is None
    source = {
        "purchase_id": "pp_1",
        "poll_after_seconds": 5,
        "next_action": {"kind": "authenticate", "url": "https://example.com"},
        "detail": {"state": "paying", "poll_after_seconds": 5, "hosted_url": "https://example.com"},
    }
    snapshot = copy.deepcopy(source)
    out = recon.poll_only(source)
    assert out == {
        "purchase_id": "pp_1",
        "poll_after_seconds": 5,
        "retry_allowed": False,
        "reconciliation_required": True,
        "detail": {
            "state": "paying",
            "poll_after_seconds": 5,
            "retry_allowed": False,
            "reconciliation_required": True,
        },
    }
    assert type(out["poll_after_seconds"]) is int
    assert source == snapshot


@pytest.mark.parametrize(
    "raw",
    [
        "5",
        "59",
        "3601",
        "9999",
        "-60",
        "+600",
        "600.0",
        "600s",
        "6_00",
        "abc",
        "\u0666\u0660\u0660",
        "1" * 4301,
        "9" * 5000,
        "0" * 5000 + "600",
    ],
)
def test_invalid_or_out_of_range_values_fail_closed(monkeypatch, raw):
    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, raw)
    assert recon.held_poll_after_seconds() is None
    out = recon.poll_only({"poll_after_seconds": 5, "detail": {"poll_after_seconds": 15}})
    assert out["poll_after_seconds"] == 5
    assert out["detail"]["poll_after_seconds"] == 15


@pytest.mark.parametrize("raw,expected", [("60", 60), ("600", 600), (" 600 ", 600), ("3600", 3600)])
def test_valid_range_bounds_and_whitespace(monkeypatch, raw, expected):
    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, raw)
    assert recon.held_poll_after_seconds() == expected
    out = recon.poll_only({"poll_after_seconds": 5, "detail": {"poll_after_seconds": 15}})
    assert out["poll_after_seconds"] == expected
    assert out["detail"]["poll_after_seconds"] == expected


def test_backoff_uses_max_and_preserves_non_numeric_and_missing(monkeypatch):
    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "600")
    assert recon.poll_only({"poll_after_seconds": 900})["poll_after_seconds"] == 900
    assert recon.poll_only({"poll_after_seconds": 610.75})["poll_after_seconds"] == 610.75
    assert recon.poll_only({"poll_after_seconds": 600.25})["poll_after_seconds"] == 600.25
    assert recon.poll_only({"poll_after_seconds": Decimal("610.75")})["poll_after_seconds"] == Decimal("610.75")
    assert recon.poll_only({"poll_after_seconds": 600})["poll_after_seconds"] == 600
    assert recon.poll_only({"poll_after_seconds": 0})["poll_after_seconds"] == 600
    out_float = recon.poll_only({"poll_after_seconds": 5.0})
    assert out_float["poll_after_seconds"] == 600 and type(out_float["poll_after_seconds"]) is int
    out_frac_low = recon.poll_only({"poll_after_seconds": 599.75})
    assert out_frac_low["poll_after_seconds"] == 600 and type(out_frac_low["poll_after_seconds"]) is int
    assert recon.poll_only({"poll_after_seconds": True})["poll_after_seconds"] is True
    assert recon.poll_only({"poll_after_seconds": False})["poll_after_seconds"] is False
    assert recon.poll_only({"poll_after_seconds": "5"})["poll_after_seconds"] == "5"
    assert recon.poll_only({"poll_after_seconds": float("inf")})["poll_after_seconds"] == float("inf")
    nan_val = recon.poll_only({"poll_after_seconds": float("nan")})["poll_after_seconds"]
    assert nan_val != nan_val
    assert "poll_after_seconds" not in recon.poll_only({"state": "paying"})


def test_env_is_read_per_call(monkeypatch):
    source = {"poll_after_seconds": 5, "detail": {"poll_after_seconds": 5}}
    monkeypatch.delenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, raising=False)
    assert recon.poll_only(source)["poll_after_seconds"] == 5

    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "600")
    out_on = recon.poll_only(source)
    assert out_on["poll_after_seconds"] == 600
    assert out_on["detail"]["poll_after_seconds"] == 600

    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "off")
    out_off = recon.poll_only(source)
    assert out_off["poll_after_seconds"] == 5
    assert out_off["detail"]["poll_after_seconds"] == 5


def test_terminal_none_poll_after_is_never_replaced(monkeypatch):
    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "600")
    source = {"state": "completed", "poll_after_seconds": None, "detail": {"poll_after_seconds": None}}
    snapshot = copy.deepcopy(source)
    out = recon.poll_only(source, held=True)
    assert out["poll_after_seconds"] is None
    assert out["detail"]["poll_after_seconds"] is None
    assert out["reconciliation_required"] is True
    assert source == snapshot


def test_held_false_never_alters_poll_after_seconds(monkeypatch):
    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "600")
    source = {
        "purchase_id": "pp_1",
        "poll_after_seconds": 5,
        "next_action": {"kind": "open_url", "url": "https://example.com"},
        "detail": {"poll_after_seconds": 15, "hosted_url": "https://example.com"},
    }
    snapshot = copy.deepcopy(source)
    out = recon.poll_only(source, held=False)
    assert out["poll_after_seconds"] == 5
    assert out["detail"]["poll_after_seconds"] == 15
    assert out["retry_allowed"] is False
    assert "reconciliation_required" not in out
    assert "reconciliation_required" not in out["detail"]
    assert "next_action" not in out
    assert "hosted_url" not in out["detail"]
    assert source == snapshot


@pytest.mark.parametrize("state,base_poll", [("paying", 5), ("awaiting_authorization", 15)])
def test_held_a2a_build_view_and_unified_envelope(monkeypatch, state, base_poll):
    row = _held_a2a_row(state=state)
    parent = _unified_parent("a2a", row["id"])

    monkeypatch.delenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, raising=False)
    default_detail = a2a_purchase_view.build_view(row, now=_NOW)
    assert default_detail["reconciliation_required"] is True
    assert default_detail["retry_allowed"] is False
    assert default_detail["poll_after_seconds"] == base_poll
    default_body = purchase_view.unified_body(parent, default_detail)
    assert default_body["poll_after_seconds"] == base_poll
    assert default_body["detail"]["poll_after_seconds"] == base_poll

    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "600")
    held_detail = a2a_purchase_view.build_view(row, now=_NOW)
    assert held_detail["reconciliation_required"] is True
    assert held_detail["retry_allowed"] is False
    assert held_detail["poll_after_seconds"] == 600
    assert "hosted_url" not in held_detail
    held_body = purchase_view.unified_body(parent, held_detail)
    assert held_body["poll_after_seconds"] == 600
    assert held_body["detail"]["poll_after_seconds"] == 600
    assert held_body["reconciliation_required"] is True
    assert "next_action" not in held_body


def test_non_held_and_terminal_a2a_build_view_unchanged_when_enabled(monkeypatch):
    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "600")
    active = _held_a2a_row(state="paying", last_error_code=None, pending_write=None)
    active_view = a2a_purchase_view.build_view(active, now=_NOW)
    assert "reconciliation_required" not in active_view
    assert active_view["poll_after_seconds"] == 5

    terminal = _held_a2a_row(state="completed", terminal_at=_NOW)
    terminal_view = a2a_purchase_view.build_view(terminal, now=_NOW)
    assert "reconciliation_required" not in terminal_view
    assert terminal_view["poll_after_seconds"] is None


@pytest.mark.parametrize("rail,state", [("a2a", "paying"), ("reap", "awaiting_approval")])
def test_unified_body_backoffs_both_levels_without_mutating_detail(monkeypatch, rail, state):
    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "600")
    parent = _unified_parent(rail, f"{rail}_1")
    detail = {
        "state": state,
        "reconciliation_required": True,
        "poll_after_seconds": 5,
        "hosted_url": "https://example.com/pay",
        "totals": {"currency": "USD", "quoted_total_minor": 1200},
    }
    snapshot = copy.deepcopy(detail)
    body = purchase_view.unified_body(parent, detail)
    assert body["poll_after_seconds"] == 600
    assert body["detail"]["poll_after_seconds"] == 600
    assert body["reconciliation_required"] is True
    assert body["detail"]["reconciliation_required"] is True
    assert "next_action" not in body
    assert "hosted_url" not in body["detail"]
    assert detail == snapshot


def test_unified_body_keeps_terminal_none_when_reconciliation_flagged(monkeypatch):
    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "600")
    parent = _unified_parent("reap", "rp_done")
    detail = {"state": "completed", "reconciliation_required": True, "poll_after_seconds": None}
    body = purchase_view.unified_body(parent, detail)
    assert body["poll_after_seconds"] is None
    assert body["detail"]["poll_after_seconds"] is None


def test_held_reap_poll_only_and_unified_envelope(monkeypatch):
    parent = _unified_parent("reap", "rp_held_1")
    raw_body = _reap_body(state="awaiting_approval", poll_after=15)
    snapshot = copy.deepcopy(raw_body)

    monkeypatch.delenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, raising=False)
    default_reap = recon.poll_only(raw_body)
    assert default_reap["poll_after_seconds"] == 15
    assert default_reap["contact_reentry_required"] is False

    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "600")
    held_reap = recon.poll_only(raw_body)
    assert held_reap["poll_after_seconds"] == 600
    assert held_reap["reconciliation_required"] is True
    assert held_reap["retry_allowed"] is False
    assert held_reap["contact_reentry_required"] is False
    assert "hosted_url" not in held_reap
    assert "approval_deadline" not in held_reap
    assert raw_body == snapshot

    unified = purchase_view.unified_body(parent, held_reap)
    assert unified["poll_after_seconds"] == 600
    assert unified["detail"]["poll_after_seconds"] == 600


@pytest.mark.parametrize("rail,state", [("a2a", "awaiting_authorization"), ("reap", "awaiting_approval")])
async def test_unified_purchase_projects_backoff_on_both_levels(monkeypatch, rail, state):
    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "600")
    parent = _unified_parent(rail, f"{rail}_held_1")
    raw_detail = {
        "state": state,
        "reconciliation_required": True,
        "poll_after_seconds": 5,
        "totals": {"currency": "USD"},
    }

    async def _fake_owner_view(**kwargs):
        return raw_detail

    if rail == "a2a":
        monkeypatch.setattr(a2a_purchase_view, "owner_view", _fake_owner_view)
    else:
        import routes.agent_commerce_reap as reap_routes

        monkeypatch.setattr(reap_routes, "_owner_view", _fake_owner_view)

    body, problem = await purchase_view.unified_purchase(
        parent, agent_id="agent_1", agent_user_ref_hash="hash_1"
    )
    assert problem is None
    assert body["poll_after_seconds"] == 600
    assert body["detail"]["poll_after_seconds"] == 600
    assert raw_detail["poll_after_seconds"] == 5


async def test_recheck_stored_action_backoff_only_when_held_and_never_mutates(monkeypatch):
    monkeypatch.setenv(recon.HELD_PURCHASE_POLL_AFTER_SECONDS_ENV, "600")
    stored = {
        "purchase_id": "pp_a2a_1",
        "rail": "a2a",
        "rail_purchase_id": "ap_1",
        "rail_state": "awaiting_authorization",
        "state": "awaiting_buyer_authorization",
        "poll_after_seconds": 15,
        "next_action": {"type": "open_url", "kind": "approval", "url": "https://pay.example.com/a"},
        "detail": {
            "state": "awaiting_authorization",
            "poll_after_seconds": 15,
            "hosted_url": "https://pay.example.com/a",
        },
    }
    snapshot = copy.deepcopy(stored)

    async def _get_parent(purchase_id, agent_id):
        return {
            "id": purchase_id,
            "rail": "a2a",
            "rail_purchase_id": "ap_1",
            "agent_user_ref_hash": "hash_1",
        }

    async def _live_held(parent, *, agent_id, agent_user_ref_hash):
        return {"reconciliation_required": True, "poll_after_seconds": 600}, None

    monkeypatch.setattr(parents, "get_for_agent", _get_parent)
    monkeypatch.setattr(purchase_view, "unified_purchase", _live_held)

    held_out = await recon.recheck_stored_action(stored, agent_id="agent_1")
    assert held_out["reconciliation_required"] is True
    assert held_out["poll_after_seconds"] == 600
    assert held_out["detail"]["poll_after_seconds"] == 600
    assert "next_action" not in held_out
    assert stored == snapshot

    async def _transient_error(purchase_id, agent_id):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(parents, "get_for_agent", _transient_error)
    fallback_out = await recon.recheck_stored_action(stored, agent_id="agent_1")
    assert "reconciliation_required" not in fallback_out
    assert fallback_out["retry_allowed"] is False
    assert fallback_out["poll_after_seconds"] == 15
    assert fallback_out["detail"]["poll_after_seconds"] == 15
    assert "next_action" not in fallback_out
    assert stored == snapshot
