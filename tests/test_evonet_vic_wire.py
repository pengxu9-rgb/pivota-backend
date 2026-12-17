"""Historical Agenzo request and response fixtures. No provider I/O."""
from dataclasses import asdict, replace
import json

import pytest

from services.payment_orchestration.evonet_vic_wire import SANDBOX_DEFAULT_STORE, Observation, Wire, build, parse
from tests.test_vic_provider import CREATE, DRAW, REVOKE

PATH = "/api/token/v1/payment-tokens"
ROOT = "ptk_root"
CHILD = "ptk_child"
LINK = "https://verify.example.test/challenge?ticket=private"
SCOPE = dict(now=100, member_id="pvm_member", method_id="pm_selected", provider_id="store_1")
ACTIVE = dict(id=ROOT, status="ACTIVE", type="network_token", payment_brand="visa")
ROUTE = {key: value for key, value in SCOPE.items() if key != "now"}


def test_create_uses_exact_cents_scope_order_and_explicit_limit():
    call = build(CREATE, root_id=None, **SCOPE)
    assert call == Wire("POST", PATH + "/create", {"Idempotency-Key": CREATE.operation_id}, {
        "type": "network_token", "payment_method_id": "pm_selected", "currency": "USD",
        "member_id": "pvm_member", "external_transaction_id": CREATE.purchase_id, "provider_id": "store_1",
        "visa": {"order_amount_cents": 1500, "merchant_order_id": CREATE.purchase_id, "usage": "reusable",
                 "max_amount_cents": 9000, "dynamic_data_type": "DAVV"},
    })
    assert SCOPE["member_id"] not in repr(call)


def test_draw_inherits_the_original_grant_and_cannot_replace_method_or_scope():
    call = build(DRAW, root_id=ROOT, **SCOPE)
    assert call == Wire("POST", PATH + "/ptk_root/visa/draw", {"Idempotency-Key": DRAW.operation_id}, {
        "member_id": "pvm_member", "currency": "USD", "external_transaction_id": DRAW.purchase_id,
        "order_amount_cents": 1500, "dynamic_data_type": "DAVV",
    })
    assert ROOT not in repr(call)


def test_revoke_is_scoped_and_bodyless_even_after_expiry():
    call = build(REVOKE, root_id=ROOT, **{**SCOPE, "now": 201})
    assert call == Wire("POST", PATH + "/ptk_root/revoke?member_id=pvm_member",
                        {"Idempotency-Key": REVOKE.operation_id}, None)


@pytest.mark.parametrize("req,root,lookup", [(CREATE, None, ROOT), (DRAW, ROOT, CHILD), (REVOKE, ROOT, ROOT)])
def test_recovery_is_only_a_read_even_after_expiry(req, root, lookup):
    call = build(req, root_id=root, lookup_id=lookup, **{**SCOPE, "now": 201})
    assert call == Wire("GET", f"{PATH}/{lookup}", {}, None)


@pytest.mark.parametrize("req,root", [(CREATE, None), (DRAW, ROOT)])
def test_enforce_write_bounds_before_building_request(req, root):
    max_order = replace(req, amount_minor=99_999_999, limit_minor=99_999_999_999)
    assert build(max_order, root_id=root, **SCOPE).method == "POST"
    for bad in (replace(req, amount_minor=True), replace(req, amount_minor=1.0),
                replace(max_order, amount_minor=100_000_000), replace(req, limit_minor=100_000_000_000),
                replace(req, amount_minor=req.limit_minor + 1), replace(req, expires_at=SCOPE["now"]),
                replace(req, currency="CAD"), replace(req, operation_id=req.operation_id + "\n")):
        with pytest.raises(ValueError):
            build(bad, root_id=root, **SCOPE)


@pytest.mark.parametrize("req,root,lookup", [
    (CREATE, ROOT, None), (DRAW, None, None), (DRAW, ROOT, ROOT), (REVOKE, ROOT, CHILD),
    (REVOKE, None, ROOT), (DRAW, ROOT, ""), (CREATE, None, "ptk_../foo"),
    (DRAW, "ptk_foo%2Fbar", None), (REVOKE, "ptk_x?member_id=wrong", None),
])
def test_reject_root_child_confusion_and_path_injection(req, root, lookup):
    with pytest.raises(ValueError):
        build(req, root_id=root, lookup_id=lookup, **SCOPE)


@pytest.mark.parametrize("field", ["member_id", "method_id", "provider_id"])
def test_reject_missing_or_malformed_identity_or_routing(field):
    for bad in ((None,) if field != "provider_id" else ()) + (True, "", "/path", "a&b", "m\n", "x" * 129):
        with pytest.raises(ValueError):
            build(CREATE, root_id=None, **{**SCOPE, field: bad})


def test_the_default_store_is_the_marker_never_a_missing_id():
    # Measured 12-16: a create without provider_id settles on the developer's default store (provider_id null).
    # Only the explicit marker selects it; it is never sent, and an absent id selects nothing.
    body = build(CREATE, root_id=None, **{**SCOPE, "provider_id": SANDBOX_DEFAULT_STORE}).body
    assert "provider_id" not in body and body["payment_method_id"] == "pm_selected"
    for absent in (None, ""):
        with pytest.raises(ValueError):
            build(CREATE, root_id=None, **{**SCOPE, "provider_id": absent})


def _reply(**patch):
    return json.dumps({"code": "0000", "data": {**ACTIVE, **patch}}).encode()


def test_only_minimal_observation_leaves_parser():
    challenge = parse(200, _reply(status="PENDING", payment_url=LINK, payment_url_expires_in=600))
    assert challenge == Observation(ROOT, "PENDING", LINK)
    assert LINK not in repr(challenge) and ROOT not in repr(challenge)
    active = parse(200, _reply(id=CHILD, network_token={
        "brand": "Visa", "dynamic_data_type": "DAVV", "value": "private", "cvv": "private",
    }, instruction_id="private", expires_at="private"))
    assert asdict(active) == {"token_id": CHILD, "status": "ACTIVE", "payment_url": None}
    assert parse(200, b'{"code":"0000","data":{"id":"ptk_root","status":"REVOKED"}}') == (
        Observation(ROOT, "REVOKED"))


def test_pending_without_link_is_only_a_status_read_for_the_same_create():
    raw = _reply(status="PENDING")
    assert parse(200, raw, request=CREATE, lookup_id=ROOT, **ROUTE) == Observation(ROOT, "PENDING")
    for args in (dict(request=CREATE, **ROUTE), dict(lookup_id=ROOT),
                 dict(request=CREATE, lookup_id=CHILD, **ROUTE),
                 dict(request=DRAW, root_id=CHILD, lookup_id=ROOT, **ROUTE),
                 dict(request=REVOKE, root_id=ROOT, lookup_id=ROOT, **ROUTE)):
        with pytest.raises(ValueError):
            parse(200, raw, **args)


@pytest.mark.parametrize("patch", [
    {"payment_url": None}, {"payment_url": ""}, {"payment_url": "http://example.test/"},
    {"payment_url": True}, {"member_id": "other"}, {"visa": {"status": "ACTIVE"}},
    {"network_token": {}}, {"order_amount_cents": 999}, {"payment_brand": "mastercard"},
    {"id": CHILD, "payment_url": LINK}, {"id": CHILD, "status": "ACTIVE"},
])
def test_pending_read_does_not_accept_invalid_url_or_conflicting_echoes(patch):
    raw = _reply(**{"status": "PENDING", **patch})
    with pytest.raises(ValueError):
        parse(200, raw, request=CREATE, lookup_id=ROOT, **ROUTE)


def test_scope_checked_against_provider_echoes_including_optional_visa_object():
    raw = _reply(id=CHILD, member_id="pvm_member", payment_method_id="pm_selected", currency="USD",
                 provider_id="store_1", external_transaction_id=DRAW.purchase_id, parent_payment_token_id=ROOT,
                 visa={"order_amount_cents": 1500, "merchant_order_id": DRAW.purchase_id,
                       "usage": "reusable", "max_amount_cents": 9000})
    assert parse(200, raw, request=DRAW, root_id=ROOT, member_id="pvm_member",
                 method_id="pm_selected", provider_id="store_1") == Observation(CHILD, "ACTIVE")
    with pytest.raises(ValueError):
        parse(200, raw, request=DRAW)
    with pytest.raises(ValueError):
        parse(200, raw, root_id=ROOT)


@pytest.mark.parametrize("patch", [
    {"member_id": "other"}, {"provider_id": "other"}, {"payment_method_id": "pm_other"},
    {"external_transaction_id": CREATE.purchase_id}, {"currency": "CAD"}, {"order_amount_cents": 1499},
    {"amount_cents": "1500"}, {"amount": "15.00"}, {"parent_payment_token_id": CHILD},
    {"visa": {"usage": "single"}}, {"visa": {"max_amount_cents": 9100}},
    {"visa": {"merchant_order_id": CREATE.purchase_id}}, {"network_token": {"member_id": "someone_else"}},
    {"visa": {"order_amount_cents": True}}, {"network_token": {"order_amount_cents": 1500.0}},
])
def test_reject_conflicting_echoes_even_when_token_and_status_match(patch):
    with pytest.raises(ValueError):
        parse(200, _reply(id=CHILD, **patch), request=DRAW, root_id=ROOT,
              member_id="pvm_member", method_id="pm_selected", provider_id="store_1")


@pytest.mark.parametrize("patch", [
    {"status": "FAILED"}, {"status": "PAID"}, {"status": "active"}, {"status": True},
    {"status": "PENDING"}, {"status": "REVOKED", "network_token": {"value": "private"}},
    {"status": "REVOKED", "network_token": {"cvv": "123"}}, {"status": "REVOKED", "network_token": {"cryptogram": "x"}},
    {"status": "REVOKED", "network_token": None}, {"status": "REVOKED", "network_token": "x"}, {"payment_url": LINK},
    {"id": None}, {"id": "ptk_"}, {"id": "ptk_1234567890123"}, {"id": "ptk_x/../y"},
    {"type": "vcn"}, {"payment_brand": "mastercard"}, {"network_token": {"brand": "other"}},
    {"network_token": {"status": "FAILED"}}, {"visa": {"status": "PENDING"}},
    {"network_token": {"cryptogram": "private"}}, {"network_token": {"token_cryptogram": "private"}},
    {"network_token": {"dynamic_data_type": "DAVV", "cryptogram": "private"}},
    {"network_token": {"dynamic_data_type": "TAVV"}}, {"network_token": "secret"}, {"currency": "CAD"},
    {"error": "private"}, {"reason": "authorization_limit_exceeded"}, {"payment_token_id": CHILD},
])
def test_errors_conflicts_and_wrong_network_are_inconclusive(patch):
    with pytest.raises(ValueError):
        parse(200, _reply(**patch))


@pytest.mark.parametrize("url", [
    "http://verify.example.test/", "https://user@verify.example.test/", "https://verify.example.test:8443/",
    "https://verify.example.test/#fragment", "https://verify.example.test/\n", "https://verify.example.test\\abc",
    "https://[private", LINK + "x" * 4096, None, 1,
])
def test_reject_invalid_challenge_syntax(url):
    with pytest.raises(ValueError):
        parse(200, _reply(status="PENDING", payment_url=url))


@pytest.mark.parametrize("code,raw", [
    (302, _reply()), (500, _reply()), (200.0, _reply()), (200, _reply().decode()),
    (200, b'{"code":"1403","data":{"reason":"authorization_limit_exceeded"}}'),
    (200, b'{"code":"1403","code":"0000","data":{}}'), (200, b'{"code":"0000","data":null}'),
    (200, _reply().replace(b'"id":', b'"id":"ptk_bad","id":')),
    (200, _reply().replace(b'"code":', b'"error":"private","code":')),
    (200, _reply().replace(b'"0000"', b'0')), (200, _reply().replace(b'"0000"', b'"1403"')),
    (200, _reply(ignored=float("nan"))), (200, _reply(ignored="x" * 65_536)),
    (200, b"\xffprivate"), (200, b'[{"private": '), (200, b"[" * 3000 + b"]" * 3000),
])
def test_malformed_or_ambiguous_envelopes_never_leak_parser_details(code, raw):
    with pytest.raises(ValueError) as error:
        parse(code, raw)
    assert str(error.value) == "invalid VIC token message"
    assert error.value.__context__ is None


# Synthetic compact UUIDv4 including a long digit run with an invalid card checksum.
_UUID_TOKEN = "ptk_1234567890124100ab123456789abcde"
_EMPTY_PENDING = dict(brand="", eci="", cryptogram="", expiry_date="", value="", dynamic_data_type="TAVV", cvv="")


def test_linkless_read_allows_only_exact_empty_credential_placeholder():
    args = dict(request=CREATE, lookup_id=_UUID_TOKEN, **ROUTE)
    fields = dict(id=_UUID_TOKEN, status="PENDING", network_token=_EMPTY_PENDING)
    assert parse(200, _reply(**fields), **args) == Observation(_UUID_TOKEN, "PENDING")
    assert build(CREATE, lookup_id=_UUID_TOKEN, root_id=None, **SCOPE).path == PATH + "/" + _UUID_TOKEN
    for key in _EMPTY_PENDING:
        bad = {**_EMPTY_PENDING, key: "unexpected"}
        with pytest.raises(ValueError):
            parse(200, _reply(**{**fields, "network_token": bad}), **args)
    for changes in ({"payment_url": LINK}, {"status": "ACTIVE"}, {"status": "REVOKED"},
                    {"network_token": {**_EMPTY_PENDING, "other": ""}}):
        with pytest.raises(ValueError):
            parse(200, _reply(**{**fields, **changes}), **args)
    with pytest.raises(ValueError):
        parse(200, _reply(**fields, payment_url=LINK), request=CREATE, **ROUTE)


@pytest.mark.parametrize("token", [
    _UUID_TOKEN.replace("4100", "4104"),  # checksum-valid 16 digits
    _UUID_TOKEN.replace("4100ab", "41048b"),  # same checksum-valid prefix plus another digit
    _UUID_TOKEN.replace("4100", "5100"), _UUID_TOKEN.replace("ab", "ff"),
    _UUID_TOKEN[:-1], _UUID_TOKEN + "a", _UUID_TOKEN.upper(), "ptk_" + "1" * 32,
    "ptk_1234567890124100890123456789abcd",
])
def test_long_numeric_token_fragments_remain_blocked_outside_constrained_uuid(token):
    with pytest.raises(ValueError):
        build(CREATE, lookup_id=token, root_id=None, **SCOPE)
    with pytest.raises(ValueError):
        parse(200, _reply(id=token))


def test_draw_network_token_usage_must_agree_with_child():
    args = dict(request=DRAW, root_id=ROOT, **ROUTE)
    raw = _reply(id=CHILD, usage="single", visa={"usage": "reusable"}, network_token={"usage": "single"})
    assert parse(200, raw, **args) == Observation(CHILD, "ACTIVE")
    with pytest.raises(ValueError):
        parse(200, _reply(id=CHILD, usage="single", network_token={"usage": "reusable"}), **args)


@pytest.mark.parametrize("usage", ["single", "reusable"])
@pytest.mark.parametrize("read", [True, False])
def test_draw_usage_is_bound_to_a_distinct_child_on_write_and_read(usage, read):
    args = dict(request=DRAW, root_id=ROOT, lookup_id=CHILD if read else None, **ROUTE)
    child = dict(id=CHILD, usage=usage, network_token={"dynamic_data_type": "DAVV"})
    assert parse(200, _reply(**child), **args) == Observation(CHILD, "ACTIVE")
    other = "reusable" if usage == "single" else "single"
    for changes in ({"id": ROOT}, {"parent_payment_token_id": CHILD}, {"usage": "other"}, {"usage": None},
                    {"usage": True}, {"network_token": {"usage": other}}, {"visa": {"usage": "single"}}):
        with pytest.raises(ValueError):
            parse(200, _reply(**{**child, **changes}), **args)


# --- Replies as the testing host sent them (12-16 write test; field names and statuses measured, values fake) --------

MEASURED_ROOT = dict(
    id=ROOT, type="network_token", payment_method_id="pm_selected", external_transaction_id=CREATE.purchase_id,
    provider_id=None, status="ACTIVE", developer_id="dev_fixture", member_id="pvm_member",
    created_at="2026-12-15T03:16:04+00:00", markup_fee_cents=0, markup_rate=0, preauth_total_cents=1500,
    revoked_at="", revoked_reason=None, last_synced_at="2026-12-15T03:17:00+00:00", sync_lag_seconds=0,
    network_token={"brand": "Visa", "eci": None, "cryptogram": "", "expiry_date": "12/30", "value": "TOKEN-FIXTURE",
                   "dynamic_data_type": "DAVV", "cvv": "CVV-FIXTURE"},
    payment_brand="visa", instruction_id="instr_fixture", transaction_reference_id="ref_fixture", usage="reusable",
)
EMPTIED = {"brand": "Visa", "eci": None, "cryptogram": "", "expiry_date": "12/30", "value": "", "dynamic_data_type": "DAVV",
           "cvv": ""}  # measured: a revoked token keeps its expiry date; the number, code and cryptogram are emptied
NO_STORE = dict(member_id="pvm_member", method_id="pm_selected", provider_id=SANDBOX_DEFAULT_STORE)


def _env(data):
    return json.dumps({"code": "0000", "message": "fixture", "data": data}).encode()


def test_measured_create_challenge_parses():
    raw = _env({"id": ROOT, "type": "network_token", "status": "PENDING", "payment_brand": "visa",
                "payment_method_id": "pm_selected", "amount_cents": 1500, "currency": "USD", "usage": "reusable",
                "payment_url": LINK, "payment_url_expires_in": 900})
    assert parse(200, raw, request=CREATE, root_id=None, **NO_STORE) == Observation(ROOT, "PENDING", LINK)


def test_measured_active_root_read_parses_and_drops_the_credential():
    observed = parse(200, _env(MEASURED_ROOT), request=CREATE, root_id=None, **NO_STORE)
    assert observed == Observation(ROOT, "ACTIVE")
    assert "TOKEN-FIXTURE" not in repr(observed) and "CVV-FIXTURE" not in repr(observed)


def test_measured_drawn_child_parses():
    child = {**MEASURED_ROOT, "id": CHILD, "external_transaction_id": DRAW.purchase_id}
    assert parse(200, _env(child), request=DRAW, root_id=ROOT, **NO_STORE) == Observation(CHILD, "ACTIVE")


def test_measured_revoke_reply_parses_although_it_names_the_create_order():
    # The revoke answers with the root's record: its order fields are the create's, its credential emptied.
    revoked = {**MEASURED_ROOT, "status": "REVOKED", "revoked_at": "2026-12-15T03:29:33+00:00",
               "revoked_reason": "fixture", "network_token": EMPTIED}
    assert parse(200, _env(revoked), request=REVOKE, root_id=ROOT, **NO_STORE) == Observation(ROOT, "REVOKED")
    for leak in ({"value": "TOKEN-FIXTURE"}, {"cvv": "1"}, {"cryptogram": "x"}, {"number": "x"}, {"pan": "x"}):
        with pytest.raises(ValueError):
            parse(200, _env({**revoked, "network_token": {**EMPTIED, **leak}}), request=REVOKE, root_id=ROOT,
                  **NO_STORE)


def test_a_revoke_reply_still_checks_member_method_and_store():
    revoked = {**MEASURED_ROOT, "status": "REVOKED", "network_token": EMPTIED}
    for patch in ({"member_id": "other"}, {"payment_method_id": "pm_other"}, {"provider_id": "store_1"}):
        with pytest.raises(ValueError):
            parse(200, _env({**revoked, **patch}), request=REVOKE, root_id=ROOT, **NO_STORE)
