from dataclasses import replace
from email import policy
from email.parser import BytesParser

import pytest

from scripts.order_mail.demo import STORE, round_trip, sample
from scripts.order_mail.relay import Envelope, MAX_BYTES, Refused, Relay


def setup_route(relay, binding=STORE, extract=True):
    alias = relay.allocate(binding, consent=True, verified=True, extract=extract)
    env = Envelope("event1", alias, binding.merchant_sender, True, True)
    return env, sample(env.sender, alias, extra="Reply-To: attacker@fake.invalid\r\n")


def test_offline_round_trip_and_binding(caplog):
    assert round_trip() == {"deliveries": 2, "attempts": 3}
    relay = Relay()
    env, raw = setup_route(relay)
    assert setup_route(relay)[0] == env
    relay.accept_new = False
    for change in (dict(buyer="other"), dict(app="other"), dict(destination="eve@buyer.invalid"),
                   dict(support="alt@cosmetics.invalid"), dict(purchase="new")):
        with pytest.raises(Refused):
            setup_route(relay, replace(STORE, **change))
    job = relay.receive(env, raw)
    outer = BytesParser(policy=policy.default).parsebytes(job.delivery.payload)
    assert outer["To"] == STORE.destination
    assert outer["Reply-To"] == job.delivery.reply_address
    assert next(outer.iter_attachments()).get_payload(decode=True) == raw
    assert len(relay.pending(STORE)) == 1
    assert not relay.pending(replace(STORE, app="other"))
    reply = Envelope("event1", job.delivery.reply_address, STORE.destination, True, True)
    response = sample(reply.sender, reply.recipient, body="My reply", extra=(
        f"In-Reply-To: {job.delivery.message_id}\r\nReply-To: redirect@fake.invalid\r\n"))
    with pytest.raises(Refused):
        relay.receive(reply, response)
    job.attempt("accepted")
    result = relay.receive(reply, response)
    assert result.delivery.recipient == STORE.support
    assert STORE.destination.encode() not in result.delivery.payload
    assert b"redirect" not in result.delivery.payload
    assert b"My reply" in result.delivery.payload
    assert result.delivery.reply_address is None
    assert len(relay.pending(STORE)) == 1
    assert relay.receive(reply, response) is result
    assert len(relay.outbox(STORE)) == 2
    for value in (raw.decode(), STORE.destination, env.recipient, "My reply", STORE.purchase):
        assert value not in caplog.text + repr((STORE, env, job, job.delivery, relay.pending(STORE), result))


@pytest.mark.parametrize("consent,verified", [(True, False), (False, True), (1, True)])
def test_no_unapproved_route(consent, verified):
    with pytest.raises(Refused):
        Relay().allocate(STORE, consent=consent, verified=verified, extract=False)


@pytest.mark.parametrize("address", ["real@example.com", "attacker@relay.invalid", "x@cosmetics.invalid",
                                     "one@buyer.invalid\nCc: two@buyer.invalid"])
def test_only_pinned_synthetic_destinations(address):
    with pytest.raises(Refused):
        setup_route(Relay(), replace(STORE, destination=address))


def test_similar_orders_and_thread_isolation():
    relay = Relay()
    env, raw = setup_route(relay)
    other = replace(STORE, purchase="basket2", buyer="owner2", destination="bob@buyer.invalid")
    env2, raw2 = setup_route(relay, other)
    first = relay.receive(env, raw)
    second = relay.receive(env2, raw2)
    assert env.recipient != env2.recipient
    assert first.delivery.recipient != second.delivery.recipient
    first.attempt("accepted")
    second.attempt("accepted")
    for sender, thread in [(STORE.destination, second), (other.destination, first)]:
        address = second.delivery.reply_address
        reply = Envelope("reply", address, sender, True, True)
        with pytest.raises(Refused):
            relay.receive(reply, sample(sender, address, extra=f"In-Reply-To: {thread.delivery.message_id}\r\n"))
    assert len(relay.outbox(other)) == len(relay.outbox(STORE)) == 1


@pytest.mark.parametrize("line", ["Cc: other@fake.invalid", "Bcc: hidden@fake.invalid",
                                  "To: other@fake.invalid", "From: forged@fake.invalid",
                                  "Resent-To: fake@fake.invalid", "X-Loop: true",
                                  "Auto-Submitted: auto-replied", "Content-Type: multipart/report"])
def test_reject_ambiguous_or_automatic_mail(line):
    relay = Relay()
    env, _ = setup_route(relay)
    with pytest.raises(Refused):
        relay.receive(env, sample(env.sender, env.recipient, extra=line + "\r\n"))
    assert not relay.outbox(STORE)


def test_reject_forgery_and_oversized_input():
    relay = Relay()
    env, raw = setup_route(relay)
    for bad_env, payload in [
        (replace(env, authenticated=False), b"Authentication-Results: pass\r\n" + raw),
        (replace(env, clean=False), raw), (replace(env, sender="fake@fake.invalid"), raw),
        (replace(env, recipient="wrong@relay.invalid"), raw),
        (env, raw.replace(env.sender.encode(), b"wrong@fake.invalid")),
        (env, raw.replace(env.recipient.encode(), b"wrong@relay.invalid")),
        (env, raw + b"X" * MAX_BYTES), (env, b"garbage"),
    ]:
        with pytest.raises(Refused) as exc:
            relay.receive(bad_env, payload)
        assert env.recipient not in str(exc.value)
    assert not relay.pending(STORE) and not relay.outbox(STORE)


@pytest.mark.parametrize("outcome", ["bounce", "temporary", "uncertain", "accepted"])
def test_idempotency_and_failed_delivery_recovery(outcome):
    relay = Relay()
    env, raw = setup_route(relay)
    job = relay.receive(env, raw)
    job.attempt("temporary")
    assert relay.receive(env, raw) is job
    assert relay.receive(replace(env, event="different"), raw) is job
    with pytest.raises(Refused):
        relay.receive(env, raw + b"conflict")
    with pytest.raises(Refused):
        relay.receive(replace(env, event="again"), raw + b"conflict")
    job.attempt(outcome)
    if outcome == "temporary":
        job.attempt("temporary")
    assert job.state == ("delivered" if outcome == "accepted" else "recovery")
    assert relay.outbox(STORE) == (job,)
    with pytest.raises(Refused):
        job.attempt("accepted")
    assert relay.pending(STORE)[0].raw == raw


def test_disable_extraction_and_retire_without_reassigning():
    relay = Relay()
    env, raw = setup_route(relay)
    job = relay.receive(env, raw)
    relay.disable_extraction(STORE)
    assert not relay.pending(STORE)
    another = replace(env, event="new")
    later = relay.receive(another, sample(env.sender, env.recipient, key="new"))
    assert not relay.pending(STORE)
    relay.retire(STORE)
    assert job.state == later.state == "recovery"
    with pytest.raises(Refused):
        relay.receive(env, raw)
    with pytest.raises(Refused):
        setup_route(relay, extract=False)
