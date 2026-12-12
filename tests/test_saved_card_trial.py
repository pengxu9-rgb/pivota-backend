"""Only synthetic quote facts and an ephemeral IPv4 loopback server."""
import http.client
import json
import secrets
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from scripts import saved_card_trial as trial

OWNER = "a" * 64
READ = dict(owner=OWNER, op="status")
PREPARE = dict(owner=OWNER, op="prepare", entry="link", scenario="success",
               product_url="https://store.example/products/new-shade?variant=89001234567890")


def prepare(store, scenario="success", entry="link"):
    assert store.command(READ) == (200, {"state": "idle"})
    code, view = store.command(dict(PREPARE, scenario=scenario, entry=entry))
    assert code == 200
    assert view == dict(
        state="review", scenario=scenario, entry=entry, expires_at=view["expires_at"],
        review_id=view["review_id"], merchant="store.example", product_name="New Shade",
        variant_title="Blue", currency="USD", quantity=2, unit_minor=2325, tax_minor=399,
        shipping_minor=100, total_minor=5149, network="Visa", last4="4242",
        ship_to="77 Needle Lane, Needleton, TX 78799",
    )
    assert len(bytes.fromhex(view["review_id"])) == 16
    return dict(op="confirm", owner=OWNER, review_id=view["review_id"])


@pytest.mark.parametrize("scenario,state", [
    ("success", "completed"), ("challenge", "challenge"), ("hold", "held"),
    ("changed", "changed"), ("declined", "declined"),
])
@pytest.mark.parametrize("entry", ["catalog", "link"])
def test_explicit_confirmation_only_and_one_dispatch(scenario, state, entry):
    store = trial.Trial()
    confirm = prepare(store, scenario, entry)
    row = store._reviews[OWNER]
    verify = dict(confirm, op="verify")
    assert store.command(verify) == (409, {})
    assert store.command(READ)[1]["state"] == "review"
    assert row.confirmations == row.dispatches == 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        calls = list(pool.map(store.command, [confirm] * 24))
        assert sorted(c for c, _ in calls) == [200] + [409] * 23
        assert store.command(READ)[1]["state"] == state
        assert row.confirmations == (scenario != "changed")
        if state == "challenge":
            assert row.dispatches == 0
            calls = list(pool.map(store.command, [verify] * 24))
            assert sorted(c for c, _ in calls) == [200] + [409] * 23
            state = "completed"
    for command in (PREPARE, confirm, verify, dict(confirm, op="cancel")):
        assert store.command(command) == (409, {})
    assert store.command(READ)[1]["state"] == state
    assert row.dispatches == (scenario != "changed")


def test_no_cross_owner_or_automatic_approval(monkeypatch):
    store = trial.Trial()
    confirm = prepare(store)
    for invalid in (
        {}, None, "yes", [confirm], dict(confirm, op="pay"), dict(confirm, op="yes"),
        dict(confirm, owner=None), dict(confirm, total_minor=5149), dict(confirm, approved=True),
        dict(confirm, review_id=4242), dict(confirm, review_id="4242"), dict(READ, challenge="yes"),
        dict(PREPARE, scenario="live"), dict(PREPARE, entry="other"),
        dict(PREPARE, product_url=PREPARE["product_url"] + "&discount=10"),
    ):
        assert store.command(invalid) == (400, {})
    assert store.command(dict(confirm, review_id="e" * 32)) == (409, {})
    assert store.command(dict(confirm, owner="b" * 64)) == (409, {})
    assert store.command(dict(READ, owner="b" * 64)) == (200, {"state": "idle"})
    monkeypatch.setattr(trial, "_LIMIT", 1)
    assert store.command(dict(PREPARE, owner="b" * 64)) == (409, {})
    assert store._reviews[OWNER].dispatches == 0


@pytest.mark.parametrize("challenged", [False, True])
@pytest.mark.parametrize("mode", ["cancel", "quantity", "expire", "expire_on_read"])
def test_recheck_at_both_gates(monkeypatch, mode, challenged):
    now = 1800000000
    monkeypatch.setattr(trial, "time", SimpleNamespace(time=lambda: now))
    store = trial.Trial()
    action = prepare(store, "challenge")
    row = store._reviews[OWNER]
    assert row.shown.expires_at == now + 300
    if challenged:
        assert store.command(action)[1]["state"] == "challenge"
        action = dict(action, op="verify")
    if mode == "cancel":
        assert store.command(dict(action, op="cancel"))[1]["state"] == "cancelled"
    elif mode == "quantity":
        row.current = replace(row.current, quantity=3, total_minor=7474)
        assert store.command(action)[1]["state"] == "changed"
    else:
        now += 300
        assert store.command(READ if mode == "expire_on_read" else action)[1]["state"] == "expired"
    assert store.command(action) == (409, {})
    assert row.dispatches == 0


def test_server_requires_test_opt_in():
    env = dict(PIVOTA_ENV="test", PSA_SAVED_CARD_TRIAL="1", PSA_TRIAL_PORT="41119",
               PSA_TRIAL_SECRET=secrets.token_hex(32))
    for field, value in [
        ("PIVOTA_ENV", "production"), ("PSA_SAVED_CARD_TRIAL", "true"),
        ("PSA_TRIAL_PORT", "65536"), ("PSA_TRIAL_PORT", "443"), ("PSA_TRIAL_SECRET", "A" * 64),
    ]:
        with pytest.raises(ValueError):
            trial.create_server({**env, field: value})


def test_loopback_protocol(capsys):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host, port = sock.getsockname()
    secret = secrets.token_hex(32)
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + secret}

    def send(body, path="/saved-card", **extra):
        conn = http.client.HTTPConnection(host, port, timeout=3)
        try:
            conn.request("POST", path, body=body, headers={**headers, **extra})
            reply = conn.getresponse()
            assert reply.getheader("Cache-Control") == "no-store"
            return reply.status, json.loads(reply.read())
        finally:
            conn.close()

    with trial.create_server(dict(PIVOTA_ENV="test", PSA_SAVED_CARD_TRIAL="1", PSA_TRIAL_PORT=str(port),
                                  PSA_TRIAL_SECRET=secret)) as server:
        assert server.server_address == (host, port)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            assert send(json.dumps(READ)) == (200, {"state": "idle"})
            assert send(json.dumps(READ), "/trial") == (404, {})
            for bad in (dict(Authorization="Bearer nope"), dict(Host="elsewhere"), dict(Origin="null")):
                assert send(json.dumps(READ), **bad) == (403, {})
            assert send(json.dumps(READ), **{"Content-Type": "text/plain"}) == (400, {})
            for bad in ("{", "x" * 4097, b"\xff", '{"op":"status",' + json.dumps(READ)[1:]):
                assert send(bad) == (400, {})
            assert send(json.dumps(PREPARE))[1]["state"] == "review"
            assert send(json.dumps(PREPARE)) == (409, {})
        finally:
            server.shutdown()
            thread.join()
    assert capsys.readouterr() == ("", "")
