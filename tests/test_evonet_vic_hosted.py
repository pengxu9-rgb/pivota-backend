"""The hosted path end to end: real lifecycle, review, ledger (322), broker + journal (324) and Token API client,
with only the provider faked. The fake answers the way the testing host did on 2026-12-16: a create is PENDING
with a passkey link on the API's own host; reads of PENDING carry no link; a draw over the limit is refused 1403
AND leaves a PENDING re-authorization under the draw's reference; a revoke ends the root and its children."""
from __future__ import annotations

import json
import secrets

import httpx
import pytest

from db import vic_provider_journal as store
from services.payment_orchestration import evonet_vic as adapter, evonet_vic_token_client as tokens
from services.payment_orchestration import vic_broker, vic_hosted, vic_lifecycle as vic
from tests.test_evonet_vic import trial  # noqa: F401
from tests.test_accounts_saved_card_review import case, ev, isolated_db  # noqa: F401
from tests.test_vic_approval import vic_keys  # noqa: F401
from tests.test_vic_broker import _apply_324
from tests.test_vic_review_binding import _second_review, visa  # noqa: F401

HOST = "agent-testing.agenzo.com"
_PATH = "/api/token/v1/payment-tokens"


class Evonet:
    """The provider, in memory. Tokens hold a fake credential that must never surface."""

    def __init__(self):
        self.tokens, self.calls, self.mode = {}, [], {}

    def _new(self, status, body, root=None, **extra):
        token_id = "ptk_" + "".join("a" if i % 4 == 0 else c for i, c in enumerate(secrets.token_hex(16)))
        nt = {"brand": "Visa", "dynamic_data_type": "DAVV", "expiry_date": "12/30", "value": "", "cvv": "",
              "cryptogram": ""}
        if status == "PENDING":  # measured (be#3139): the exact empty placeholder before the passkey
            nt = dict(brand="", eci="", cryptogram="", expiry_date="", value="", dynamic_data_type="TAVV", cvv="")
        self.tokens[token_id] = dict(id=token_id, type="network_token", status=status, payment_brand="visa",
                                     member_id=body["member_id"],
                                     payment_method_id=self.tokens[root]["payment_method_id"] if root
                                     else body["payment_method_id"],
                                     provider_id=None, usage="reusable", currency="USD",
                                     external_transaction_id=body["external_transaction_id"],
                                     preauth_total_cents=(body.get("visa") or body)["order_amount_cents"],
                                     network_token=nt, **extra)
        return token_id

    def activate(self, token_id):
        self.tokens[token_id]["status"] = "ACTIVE"
        self.tokens[token_id]["network_token"] = {"brand": "Visa", "dynamic_data_type": "DAVV", "expiry_date": "12/30",
                                                  "value": "TOKEN-FIXTURE", "cvv": "CVV-FIXTURE", "cryptogram": ""}

    def _end(self, token_id):
        self.tokens[token_id]["status"] = "REVOKED"
        self.tokens[token_id]["network_token"].update(value="", cvv="")

    @staticmethod
    def _ok(data):
        return httpx.Response(200, json={"code": "0000", "message": "ok", "data": data})

    def __call__(self, request):
        self.calls.append(request)
        assert request.headers["user-agent"] == "pivota-backend" and request.url.host == HOST
        path = request.url.path.removeprefix(_PATH)
        if request.method == "GET":
            if path == "":
                return self._ok([t for t in self.tokens.values() if t["member_id"] == request.url.params["member_id"]])
            return self._ok(self.tokens[path.lstrip("/")])
        body = json.loads(request.content or b"{}")
        if path == "/create":
            if self.mode.pop("create", "ok") == "refused":
                return httpx.Response(400, json={"code": "1400", "message": "Something new.", "data": {}})
            token_id = self._new("PENDING", body)
            link = f"https://{HOST}/passkey?ticket=" + secrets.token_hex(8)
            # Measured: the create's answer carries the link and no credential object.
            answer = {k: v for k, v in self.tokens[token_id].items() if k != "network_token"}
            return self._ok({**answer, "payment_url": link, "payment_url_expires_in": 900})
        root = path.split("/")[1]
        if path.endswith("/visa/draw"):
            mode = self.mode.pop("draw", "ok")
            if mode == "over_limit":
                self._new("PENDING", body, root)  # measured: the refusal leaves a re-authorization behind
                return httpx.Response(400, json={"code": "1403", "error_code": "INVALID_PAYMENT_METHOD",
                                                 "message": "This purchase is more than the remaining authorized "
                                                            "amount. Ask the cardholder to authorize again.",
                                                 "data": {"reason": "x"}})
            child = self._new("ACTIVE", body, root)
            self.activate(child)
            if mode == "lost":
                raise httpx.ReadTimeout("answer lost")
            return self._ok(self.tokens[child])
        if path.endswith("/revoke"):
            for t in list(self.tokens.values()):
                if t["member_id"] == self.tokens[root]["member_id"] and t["status"] != "PENDING":
                    self._end(t["id"])
            return self._ok(self.tokens[root])
        raise AssertionError(path)


@pytest.fixture
async def hosted(trial, case, isolated_db, monkeypatch):  # noqa: F811
    first, scope, _offline_broker, signed = trial
    await _apply_324(case.db, isolated_db[1])
    monkeypatch.setattr(store, "database", case.db)
    monkeypatch.setenv(store.KEY_ENV, secrets.token_hex(32))
    monkeypatch.setenv(tokens.ENABLED_ENV, "1")
    monkeypatch.setenv(adapter.HOSTED_WRITES, "1")
    monkeypatch.setenv(vic_broker.PROVIDER_ENV, "@default")
    monkeypatch.setenv(vic_broker.ALLOW_DEFAULT_STORE_ENV, "1")
    monkeypatch.setenv(tokens.BASE_URL_ENV, "https://" + HOST)
    monkeypatch.setenv(tokens.API_KEY_ENV, "k" * 40)
    monkeypatch.setattr(tokens, "is_production_runtime", lambda: False)
    evonet = Evonet()
    real = tokens.from_env

    def from_env(*, transport=None):
        return real(transport=httpx.MockTransport(evonet))

    monkeypatch.setattr(tokens, "from_env", from_env)
    # The hosted path never needs the laptop-only switch.
    monkeypatch.delenv("PIVOTA_ENV", raising=False)
    return first, scope, signed, evonet


def service(case):
    return vic.Lifecycle(vic_hosted.provider(case.cookie))


async def _granted(case, visa, hosted):  # noqa: F811
    first, scope, signed, evonet = hosted
    create = await signed(visa, "create")
    initial = await service(case).submit(**visa, approval=create)
    assert initial.status == "challenge"
    root, = evonet.tokens
    evonet.activate(root)  # the buyer completes the passkey
    issued = await service(case).recover(cookie=case.cookie, purchase_id=case.pid)
    assert issued.status == "issued" and not issued.payment_authorized
    return root, issued


async def test_create_passkey_draw_and_revoke_through_the_hosted_client(case, visa, hosted):
    first, scope, signed, evonet = hosted
    root, issued = await _granted(case, visa, hosted)
    row = await store.row(issued.operation_id)
    assert (row["member_id"], row["method_id"], row["provider_id"]) == (first["member_id"], "pm_1", "@default")
    assert row["challenge_cipher"] is None and row["passkey_seen_at"] is not None
    assert (await vic.ledger.balance(vic.ledger.Scope(*(await vic._owner(case.cookie)),
                                                      scope["authorization_id"])))["remaining_minor"] == 10400

    second, _ = await _second_review(case, first)
    drawn = await service(case).submit(**second, approval=await signed(second, "draw"))
    assert drawn.status == "issued"
    child = (await store.row(drawn.operation_id))["token_id"]
    assert child != root and evonet.tokens[child]["external_transaction_id"] == second["purchase_id"]

    assert (await service(case).revoke(**scope)).status == "revoked"
    posts = [json.loads(c.content) if c.content else None for c in evonet.calls if c.method == "POST"]
    assert [c.url.path.removeprefix(_PATH) for c in evonet.calls if c.method == "POST"] == [
        "/create", f"/{root}/visa/draw", f"/{root}/revoke"]
    assert "provider_id" not in posts[0] and posts[0]["visa"]["max_amount_cents"] == 20000
    assert all(c.headers["x-api-key"] == "k" * 40 for c in evonet.calls)
    for table in ("vic_provider_journal", "vic_operations", "vic_authorizations"):
        dump = json.dumps([dict(r) for r in await case.db.fetch_all(f"SELECT * FROM {table}")], default=str)
        assert "TOKEN-FIXTURE" not in dump and "CVV-FIXTURE" not in dump and "ticket=" not in dump


async def test_an_over_limit_draw_is_declined_and_its_leftover_never_adopted(case, visa, hosted):
    first, scope, signed, evonet = hosted
    await _granted(case, visa, hosted)
    second, _ = await _second_review(case, first)
    evonet.mode["draw"] = "over_limit"
    drawn = await service(case).submit(**second, approval=await signed(second, "draw"))
    assert drawn.status == "declined"
    row = await store.row(drawn.operation_id)
    assert row["token_id"] is None  # the PENDING re-authorization under our reference is not ours to keep
    assert (await service(case).recover(cookie=case.cookie, purchase_id=second["purchase_id"])).status == "declined"


async def test_a_lost_draw_answer_is_recovered_by_our_reference(case, visa, hosted):
    first, scope, signed, evonet = hosted
    root, _ = await _granted(case, visa, hosted)
    second, _ = await _second_review(case, first)
    evonet.mode["draw"] = "lost"
    drawn = await service(case).submit(**second, approval=await signed(second, "draw"))
    assert drawn.status == "unknown"
    assert len([c for c in evonet.calls if c.url.path.endswith("/visa/draw")]) == 1  # never resent
    recovered = await service(case).recover(cookie=case.cookie, purchase_id=second["purchase_id"])
    assert recovered.status == "issued"
    lists = [c for c in evonet.calls if c.method == "GET" and c.url.path == _PATH]
    assert lists and lists[-1].url.params["member_id"] == first["member_id"]


async def test_writes_need_their_own_switch_and_reads_still_work(case, visa, hosted, monkeypatch):
    first, scope, signed, evonet = hosted
    monkeypatch.delenv(adapter.HOSTED_WRITES)
    blocked = await service(case).submit(**visa, approval=await signed(visa, "create"))
    assert blocked.status in ("unknown", "declined") and not any(c.method == "POST" for c in evonet.calls)


async def test_a_passkey_link_on_another_host_is_refused(case, visa, hosted, monkeypatch):
    first, scope, signed, evonet = hosted
    real = evonet.__call__

    def elsewhere(request):
        answer = real(request)
        if request.url.path.endswith("/create"):
            data = answer.json()
            data["data"]["payment_url"] = "https://evil.example/passkey"
            return httpx.Response(200, json=data)
        return answer

    monkeypatch.setattr(Evonet, "__call__", lambda self, r: elsewhere(r))
    result = await service(case).submit(**visa, approval=await signed(visa, "create"))
    assert result.status == "unknown"
    assert all(r["challenge_cipher"] is None for r in await case.db.fetch_all("SELECT * FROM vic_provider_journal"))


def test_provider_is_none_until_switched_on(monkeypatch):
    monkeypatch.delenv(tokens.ENABLED_ENV, raising=False)
    assert vic_hosted.provider("cookie") is None


def test_provider_refuses_without_the_journal_key(monkeypatch):
    monkeypatch.setenv(tokens.ENABLED_ENV, "1")
    monkeypatch.setenv(tokens.BASE_URL_ENV, "https://" + HOST)
    monkeypatch.setenv(tokens.API_KEY_ENV, "k" * 40)
    monkeypatch.setattr(tokens, "is_production_runtime", lambda: False)
    monkeypatch.delenv(store.KEY_ENV, raising=False)
    with pytest.raises(vic_hosted.HostedConfigError):
        vic_hosted.provider("cookie")
    assert isinstance(vic_broker.Broker, type)


async def test_a_refusal_we_do_not_recognize_keeps_the_hold(case, visa, hosted):
    first, scope, signed, evonet = hosted
    evonet.mode["create"] = "refused"
    result = await service(case).submit(**visa, approval=await signed(visa, "create"))
    assert result.status == "unknown"  # only over_limit / not_active prove nothing was issued
    assert (await vic.ledger.balance(vic.ledger.Scope(*(await vic._owner(case.cookie)),
                                                      scope["authorization_id"])))["reserved_minor"] == 9600


async def test_switching_the_client_off_stops_a_provider_already_built(case, visa, hosted, monkeypatch):
    first, scope, signed, evonet = hosted
    built = service(case)
    monkeypatch.delenv(tokens.ENABLED_ENV)
    result = await built.submit(**visa, approval=await signed(visa, "create"))
    assert result.status in ("unknown", "declined") and evonet.calls == []
