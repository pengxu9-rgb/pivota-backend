"""Run with python -m scripts.order_mail.demo. Only synthetic mail and count diagnostics."""
from .relay import Binding, Envelope, Relay

STORE = Binding("basket1", "owner1", "app1", "cosmetics", "alice@buyer.invalid",
                "orders@cosmetics.invalid", "help@cosmetics.invalid")


def sample(sender, recipient, *, subject="Store update", body="Thank you.", key="one", extra=""):
    return (f"From: {sender}\r\nTo: {recipient}\r\nMessage-ID: <{key}@fixture.invalid>\r\n"
            f"Subject: {subject}\r\n{extra}\r\n{body}").encode("ascii")


def round_trip():
    relay = Relay()
    alias = relay.allocate(STORE, consent=True, verified=True, extract=False)
    inbound = Envelope("one", alias, STORE.merchant_sender, True, True)
    first = relay.receive(inbound, sample(inbound.sender, alias))
    first.attempt("temporary")
    first.attempt("accepted")
    reply = Envelope("two", first.delivery.reply_address, STORE.destination, True, True)
    second = relay.receive(reply, sample(reply.sender, reply.recipient, key="two",
                           body="Can I exchange this?", extra=f"In-Reply-To: {first.delivery.message_id}\r\n"))
    second.attempt("accepted")
    return {"deliveries": sum(job.state == "delivered" for job in relay.outbox(STORE)),
            "attempts": sum(job.attempts for job in relay.outbox(STORE))}


if __name__ == "__main__":
    print(round_trip())
