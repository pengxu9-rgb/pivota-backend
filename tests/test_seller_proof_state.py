"""The seller proof state rules (ADR-029 Amendment 3 item 6)."""

import ast
import re
from pathlib import Path

import pytest

from services import seller_proof_state as sps

WORKER = Path(__file__).resolve().parents[1] / "services" / "payment_orchestration" / "a2a_rail_worker.py"
_CODE = re.compile(r"^[a-z0-9_:.-]{1,64}$")
#: Module constants of the worker that are not outcome codes.
# MC_AWAIT on main (#3209) is a paid_sent schedule variant like _AWAIT.
_NOT_CODES = {"_AWAIT", "MC_AWAIT", "CEILING_SOURCE_ALLOWANCE_V1", "VIC_ORDER_PREFIX", "CHECKOUT_ORDER_ID_PREFIX",
              "RUN_CONDITION_RAIL"}
_CODE_KWARGS = {"last_error_code", "refusal_reason", "code"}
_CODE_POSITION = {
    "_token_failed": 2, "_hold_before_paying": 2, "_vic_hold": 1, "_checkout_hold": 1,
    "_checkout_failed": 1, "_release_held": 1, "_cancel_checkout": 1, "_limit_fall_back": 1,
    "_parked": 1,
}


def _worker_codes(source=None):
    tree = ast.parse(WORKER.read_text() if source is None else source)
    codes = set()
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        for t in targets:
            if (isinstance(t, ast.Name) and t.id.isupper() and t.id not in _NOT_CODES
                    and isinstance(value, ast.Constant) and isinstance(value.value, str)
                    and _CODE.match(value.value)):
                codes.add(value.value)
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg in _CODE_KWARGS:
            value = node.value
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                pos = _CODE_POSITION.get(node.func.id)
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "release":
                pos = 1  # step.release(seconds, code)
            else:
                continue
            if pos is None or len(node.args) <= pos:
                continue
            value = node.args[pos]
        else:
            continue
        if isinstance(value, ast.Constant) and isinstance(value.value, str) and _CODE.match(value.value):
            codes.add(value.value)
    return codes


def _groups_of(code):
    groups = [name for name, members in (("block_any", sps.BLOCK_ANY), ("block_in_trial", sps.BLOCK_IN_TRIAL),
                                         ("never", sps.NEVER_BLOCKS)) if code in members]
    if not groups and code.startswith(sps.NEVER_BLOCKS_PREFIXES):
        groups = ["never"]
    return groups


def test_every_worker_code_sits_in_exactly_one_group():
    codes = _worker_codes()
    assert len(codes) > 50, "the worker scan found too few codes; the parser is probably wrong"
    unplaced = sorted(c for c in codes if len(_groups_of(c)) != 1)
    assert not unplaced, f"place these rail worker codes in exactly one proof-state group: {unplaced}"


def test_positional_codes_are_scanned_without_treating_states_as_codes():
    codes = _worker_codes("""
_token_failed(s, "quoting", "mc_picker_mismatch")
_checkout_hold(s, "new_hold")
s.release(60, "new_wait")
other(s, "not_a_code")
""")
    assert codes == {"mc_picker_mismatch", "new_hold", "new_wait"}
    assert _groups_of("mc_picker_mismatch") == ["never"]
    assert not _groups_of("new_hold")


def test_groups_are_disjoint_and_hold_the_adr_codes():
    assert not (sps.BLOCK_ANY & sps.BLOCK_IN_TRIAL)
    assert not (sps.BLOCK_ANY & sps.NEVER_BLOCKS)
    assert not (sps.BLOCK_IN_TRIAL & sps.NEVER_BLOCKS)
    assert sps.BLOCK_ANY == {"checkout_total_over_approved", "vic_total_over_approved", "vic_currency_mismatch"}
    assert sps.BLOCK_IN_TRIAL == {"vic_checkout_failed"}
    for c in ("card_declined", "payment_declined", "vic_authorization_declined", "checkout_payment_reached_declined",
              "checkout_confirm_total_refused", "shipping_market_mismatch", "merchant_check_unavailable",
              "seller_blocked", "trial_order_open", "trial_over_cap", "trial_cap_currency", "trial_total_unknown",
              "proof_state_unavailable", "proof_seller_unseated",
              "http_error", "auth_failed", "protocol_error", "rail_read_failed", "worker_error"):
        assert c in sps.NEVER_BLOCKS


def _s(state=sps.TRIAL, good=0, counted=()):
    return sps.ProofState("shop.example.com", "US", state=state, good_orders=good, counted=frozenset(counted),
                          blocked_code="x" if state == sps.BLOCKED else None)


@pytest.mark.parametrize("state", [sps.TRIAL, sps.PROVEN])
@pytest.mark.parametrize("code", sorted(sps.BLOCK_ANY))
def test_block_any_blocks_in_trial_and_proven(state, code):
    t = sps.on_worker_code(_s(state), code)
    assert t.after.state == sps.BLOCKED and t.after.blocked_code == code


def test_block_any_with_prefix_still_blocks():
    assert sps.on_worker_code(_s(), "vic:vic_total_over_approved").after.state == sps.BLOCKED


def test_block_in_trial_only_in_trial():
    assert sps.on_worker_code(_s(sps.TRIAL), "vic_checkout_failed").after.state == sps.BLOCKED
    assert sps.on_worker_code(_s(sps.PROVEN), "vic_checkout_failed").after.state == sps.PROVEN


@pytest.mark.parametrize("code", ["card_declined", "worker_error", "token_step_refused_production", "something_new",
                                  None, "", "outcome_unknown:worker_error"])
def test_never_codes_change_nothing(code):
    s = _s(sps.TRIAL, 2, {"ap_a", "ap_b"})
    assert not sps.on_worker_code(s, code).changed


@pytest.mark.parametrize("signal", sorted(sps.BLOCK_ANY_SIGNALS))
def test_signals_block_even_proven(signal):
    assert sps.on_signal(_s(sps.PROVEN, 5), signal).after.state == sps.BLOCKED


def test_buyer_refund_signal_does_not_block():
    assert not sps.on_signal(_s(sps.PROVEN), sps.BUYER_REFUND).changed


def test_three_good_orders_make_proven_counted_once_each():
    s = _s()
    s = sps.on_good_order(s, "ap_1").after
    s = sps.on_good_order(s, "ap_1").after  # the same purchase again
    s = sps.on_good_order(s, "ap_2").after
    assert (s.state, s.good_orders) == (sps.TRIAL, 2)
    t = sps.on_good_order(s, "ap_3")
    assert (t.after.state, t.after.good_orders, t.why) == (sps.PROVEN, 3, "proven")


def test_good_orders_needed_is_configurable():
    assert sps.good_orders_to_proven({}) == 3
    assert sps.good_orders_to_proven({"SELLER_PROOF_GOOD_ORDERS": "5"}) == 5
    assert sps.good_orders_to_proven({"SELLER_PROOF_GOOD_ORDERS": "0"}) == 3
    assert sps.good_orders_to_proven({"SELLER_PROOF_GOOD_ORDERS": "x"}) == 3
    assert sps.on_good_order(_s(good=1, counted={"ap_1"}), "ap_2", needed=2).after.state == sps.PROVEN


def test_blocked_stays_blocked_whatever_happens():
    s = _s(sps.BLOCKED)
    assert not sps.on_good_order(s, "ap_9").changed
    assert not sps.on_worker_code(s, "vic_total_over_approved").changed
    assert not sps.on_signal(s, "dispute").changed
    assert not sps.on_buyer_refund(s, "ap_9").changed


def test_buyer_refund_uncounts_only_in_trial():
    s = _s(sps.TRIAL, 2, {"ap_1", "ap_2"})
    t = sps.on_buyer_refund(s, "ap_1")
    assert (t.after.good_orders, t.after.counted) == (1, frozenset({"ap_2"}))
    assert not sps.on_buyer_refund(_s(sps.PROVEN, 3, {"ap_1"}), "ap_1").changed
    assert not sps.on_buyer_refund(s, "ap_x").changed


def test_good_order_definition():
    ok = dict(terminal_state="completed", merchant_order_id="1001", charged_total_minor=4200, approved_total_minor=4200)
    assert sps.is_good_order(**ok)
    assert not sps.is_good_order(**{**ok, "terminal_state": "failed"})
    assert not sps.is_good_order(**{**ok, "merchant_order_id": " "})
    assert not sps.is_good_order(**{**ok, "charged_total_minor": 4199})
    assert not sps.is_good_order(**{**ok, "charged_total_minor": None})
    assert not sps.is_good_order(**{**ok, "approved_total_minor": True, "charged_total_minor": True})


def test_lift_needs_a_person_and_a_reason():
    with pytest.raises(ValueError, match="not_blocked"):
        sps.lift(_s(), reason="a long enough reason", lifted_by="jack")
    with pytest.raises(ValueError, match="reason_required"):
        sps.lift(_s(sps.BLOCKED), reason="short", lifted_by="jack")
    with pytest.raises(ValueError, match="lifted_by_required"):
        sps.lift(_s(sps.BLOCKED), reason="a long enough reason", lifted_by=" ")
    t = sps.lift(_s(sps.BLOCKED, 3), reason="merchant fixed their total rounding", lifted_by="jack")
    assert (t.after.state, t.after.blocked_code, t.after.good_orders) == (sps.TRIAL, None, 3)


def test_trial_cap_default_and_config():
    assert sps.trial_cap_minor_usd({}) == 50000
    assert sps.trial_cap_minor_usd({"SELLER_PROOF_TRIAL_CAP_USD": "150"}) == 15000
    assert sps.trial_cap_minor_usd({"SELLER_PROOF_TRIAL_CAP_USD": "-1"}) == 50000
    assert sps.trial_cap_minor_usd({"SELLER_PROOF_TRIAL_CAP_USD": "abc"}) == 50000


@pytest.mark.parametrize("state,total,currency,open_order,expected", [
    (None, 4200, "USD", False, (True, "trial")),
    (sps.TRIAL, 50000, "USD", False, (True, "trial")),
    (sps.TRIAL, 50001, "USD", False, (False, "trial_over_cap")),
    (sps.TRIAL, 4200, "USD", True, (False, "trial_order_open")),
    (sps.TRIAL, 4200, "EUR", False, (False, "trial_cap_currency")),
    (sps.TRIAL, 0, "USD", False, (False, "trial_total_unknown")),
    (sps.PROVEN, 900000, "EUR", True, (True, "proven")),
    (sps.BLOCKED, 100, "USD", False, (False, "seller_blocked")),
])
def test_purchase_allowed(state, total, currency, open_order, expected):
    s = None if state is None else _s(state)
    assert sps.purchase_allowed(s, total_minor=total, currency=currency, has_open_trial_order=open_order,
                                env={}) == expected


def test_mode_defaults_off():
    assert sps.mode({}) == "off"
    assert sps.mode({"SELLER_PROOF_STATE": "REPORT"}) == "report"
    assert sps.mode({"SELLER_PROOF_STATE": "enforce"}) == "off"


def test_migration_336_is_hand_applied_and_has_a_down():
    root = Path(__file__).resolve().parents[1] / "db" / "migrations"
    up = root / "336_seller_proof_state.sql.disabled"
    assert up.read_text().splitlines()[0].startswith("-- HAND-APPLIED ONLY")
    assert "uq_seller_proof_orders_one_trial_open" in up.read_text()
    assert (root / "down" / "336_seller_proof_state_down.sql").exists()
    assert not (root / "336_seller_proof_state.sql").exists()
