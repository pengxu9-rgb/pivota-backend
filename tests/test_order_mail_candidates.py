from dataclasses import replace
from email import policy
from email.message import EmailMessage

import pytest

from scripts.order_mail import candidates
from scripts.order_mail.candidates import Case, RECEIPT, SHIPMENT
from scripts.order_mail.demo import STORE
from scripts.order_mail.relay import Envelope, Relay
from scripts.order_mail.replay import LINK, NUMBER, RECEIPT_TEXT, package, replay


def letter(relay, *, store=STORE, key="first", subject=RECEIPT, body=RECEIPT_TEXT, extract=True):
    alias = relay.allocate(store, consent=True, verified=True, extract=extract)
    env = Envelope(key, alias, store.merchant_sender, True, True)
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"], msg["To"], msg["Subject"] = env.sender, alias, subject
    msg["Message-ID"] = f"<{key}@fixture.invalid>"
    msg.set_content(body)
    return env, msg


def send(relay, **kwargs):
    env, msg = letter(relay, **kwargs)
    return relay.receive(env, msg.as_bytes())


@pytest.mark.parametrize("reference", [None, "CHECKOUTONLY", "#999999"])
def test_delayed_number_two_shipments_and_hold(reference):
    case = replay(reference)
    held = case.snapshot(purchase_resolved=False)
    assert held.disposition == "buffered" and not held.packages
    assert not held.number and not held.order_url
    active = case.snapshot(purchase_resolved=True)
    assert case.checkout_reference == reference
    assert active.number == NUMBER and active.order_url == LINK
    assert len(active.packages) == 2
    observations = active.packages["Fixture Express", "TEST00000001"]
    assert {p.reported for p in observations} == {"Label created"}
    assert {p.link for p in observations} == {"https://carrier.invalid/track/TEST00000001"}
    assert not hasattr(active, "status")


def test_same_reference_different_buyers_and_conflicting_receipts():
    relay = Relay()
    other = replace(STORE, buyer="other", purchase="other", destination="bob@buyer.invalid")
    a, b = Case(STORE, None), Case(other, None)
    send(relay, store=other)
    send(relay)
    assert a.consume(relay)["accepted"] == b.consume(relay)["accepted"] == 1
    assert a.snapshot(purchase_resolved=True).number == b.snapshot(purchase_resolved=True).number == NUMBER
    send(relay, key="later", body="Order number: #400002")
    assert a.consume(relay)["accepted"] == 1
    conflict = a.snapshot(purchase_resolved=True)
    assert conflict.disposition == "review" and not conflict.number
    assert b.snapshot(purchase_resolved=True).disposition == "candidate"


@pytest.mark.parametrize("url", ["http://cosmetics.invalid/orders/synthetic_link",
                                  "https://cosmetics.invalid.evil.invalid/orders/synthetic_link",
                                  "https://cosmetics.invalid@fake.invalid/orders/synthetic_link",
                                  "https://cosmetics.invalid/checkout/payment",
                                  LINK + "?redirect=https://fake.invalid", LINK + "/%2e%2e",
                                  "https://carrier.invalid/track/TEST00000001"])
def test_invalid_link_does_not_erase_number(url):
    relay, case = Relay(), Case(STORE, None)
    send(relay, body=RECEIPT_TEXT.replace(LINK, url))
    case.consume(relay)
    result = case.snapshot(purchase_resolved=True)
    assert result.number == NUMBER and result.order_url is None


def test_link_only_and_deduplicated_shipment_with_crossed_tracking_links():
    relay, case = Relay(), Case(STORE, "CONFIRM")
    send(relay, body=f"View order: {LINK}")
    text = package("TEST00000001", "Dispatched").replace("/track/TEST00000001", "/track/TEST00000002")
    for key in ("two", "three"):
        send(relay, key=key, subject=SHIPMENT, body=text)
    case.consume(relay)
    result = case.snapshot(purchase_resolved=True)
    assert result.order_url == LINK and result.number is None and len(result.packages) == 1
    events = next(iter(result.packages.values()))
    assert len(events) == 1 and next(iter(events)).link is None


@pytest.mark.parametrize("subject,body", [
    ("Order received", "Checkout confirmation: #400001"),
    ("Your sign-in code", RECEIPT_TEXT), ("Payment received", RECEIPT_TEXT),
    ("Reset password", RECEIPT_TEXT), ("Re: " + RECEIPT, RECEIPT_TEXT),
    ("Fwd: " + RECEIPT, RECEIPT_TEXT), (RECEIPT, "Confirmation number: #400001"),
    (RECEIPT, "Code: 123456\n" + RECEIPT_TEXT), (RECEIPT, "> Order number: #400001"),
    (RECEIPT, RECEIPT_TEXT + "\nOrder number: #400002"),
    (RECEIPT, "X" * 66000), (SHIPMENT, "Shipment status: Delivered"),
])
def test_unapproved_messages_are_still_forwarded(subject, body):
    relay, case = Relay(), Case(STORE, None)
    job = send(relay, subject=subject, body=body)
    assert case.consume(relay)["ignored"] == 1
    job.attempt("accepted")
    assert job.state == "delivered"
    assert case.snapshot(purchase_resolved=True).disposition == "empty"


@pytest.mark.parametrize("conflict", [False, True])
def test_html_alternative_and_attachments(conflict):
    relay, case = Relay(), Case(STORE, None)
    env, msg = letter(relay)
    number = "#400002" if conflict else NUMBER
    html = f'<p>Order number: {number}</p>\n<a href="{LINK}">View order</a>'
    msg.add_alternative(html, subtype="html")
    msg.add_attachment(b"Order number: #400003", maintype="text", subtype="plain", filename="evil.txt")
    relay.receive(env, msg.as_bytes())
    case.consume(relay)
    result = case.snapshot(purchase_resolved=True)
    if conflict:
        assert result.disposition == "empty"
    else:
        assert result.number == NUMBER and result.order_url == LINK


@pytest.mark.parametrize("markup", ["<script>Order number: #123456</script>",
                                     "<blockquote>Order number: #123456</blockquote>",
                                     '<p hidden>Order number: #123456</p>'])
def test_no_active_html_or_quoted_history(markup):
    relay, case = Relay(), Case(STORE, None)
    env, msg = letter(relay)
    msg.set_content(markup, subtype="html")
    relay.receive(env, msg.as_bytes())
    assert case.consume(relay)["ignored"] == 1


def test_no_evidence_from_replies_declined_routes_or_other_stores():
    other = replace(STORE, merchant="other", merchant_sender="orders@other.invalid",
                    support="help@other.invalid", purchase="other")
    relay = Relay()
    send(relay, store=other)
    assert Case(other, None).consume(relay)["ignored"] == 1
    first = send(relay, extract=False)
    first.attempt("accepted")
    reply = Envelope("second", first.delivery.reply_address, STORE.destination, True, True)
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"], msg["To"], msg["Subject"] = reply.sender, reply.recipient, RECEIPT
    msg["Message-ID"] = "<reply@fixture.invalid>"
    msg["In-Reply-To"] = first.delivery.message_id
    msg.set_content(RECEIPT_TEXT)
    relay.receive(reply, msg.as_bytes())
    assert not relay.pending(STORE)
    assert len(relay.outbox(STORE)) == 2


def test_parser_failure_is_private_and_independent_of_delivery(monkeypatch, caplog, capsys):
    relay, case = Relay(), Case(STORE, "CHECKOUTONLY")
    job = send(relay)

    def fail(raw):
        raise RuntimeError(raw.decode("ascii"))

    with monkeypatch.context() as patch:
        patch.setattr(candidates, "_parse", fail)
        assert case.consume(relay)["failed"] == 1
        job.attempt("accepted")
    assert len(relay.pending(STORE)) == 1
    assert case.consume(relay)["accepted"] == 1
    assert not relay.pending(STORE)
    result = case.snapshot(purchase_resolved=True)
    assert result.number == NUMBER and len(relay.outbox(STORE)) == 1
    assert job.state == "delivered" and job.attempts == 1
    captured = capsys.readouterr()
    output = caplog.text + captured.out + captured.err + repr((case, result, job))
    for value in (STORE.destination, STORE.merchant_sender, NUMBER, LINK, "CHECKOUTONLY"):
        assert value not in output


def test_duplicate_subjects_and_attachment_only_are_ignored():
    relay, case = Relay(), Case(STORE, None)
    env, msg = letter(relay)
    relay.receive(env, b"Subject: Reset code\r\n" + msg.as_bytes())
    second, attachment = letter(relay, key="attachment")
    attachment["Content-Disposition"] = 'attachment; filename="receipt.txt"'
    relay.receive(second, attachment.as_bytes())
    assert case.consume(relay)["ignored"] == 2
    assert not case.snapshot(purchase_resolved=True).number


def test_quoted_plain_text_and_embedded_message_do_not_override_receipt():
    relay, case = Relay(), Case(STORE, None)
    env, msg = letter(relay, body=RECEIPT_TEXT + "\n> Order number: #500002")
    _, old = letter(relay, key="previous", body="Order number: #500003")
    msg.add_attachment(old)
    relay.receive(env, msg.as_bytes())
    assert case.consume(relay)["accepted"] == 1
    assert case.snapshot(purchase_resolved=True).number == NUMBER


def test_parser_never_receives_a_buyer_reply_on_an_enabled_route():
    relay = Relay()
    forward = send(relay)
    forward.attempt("accepted")
    case = Case(STORE, None)
    assert case.consume(relay)["accepted"] == 1
    address = forward.delivery.reply_address
    incoming = Envelope("buyer", address, STORE.destination, True, True)
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"], msg["To"], msg["Subject"] = STORE.destination, address, RECEIPT
    msg["Message-ID"] = "<reply@fixture.invalid>"
    msg["In-Reply-To"] = forward.delivery.message_id
    msg.set_content("Order number: #400002")
    relay.receive(incoming, msg.as_bytes())
    assert not relay.pending(STORE)
    assert case.snapshot(purchase_resolved=True).number == NUMBER
