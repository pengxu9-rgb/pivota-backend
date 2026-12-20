"""Synthetic Judydoll-style sequence, with deliberately out-of-order arrival."""
from .candidates import Case, RECEIPT, SHIPMENT
from .demo import STORE, sample
from .relay import Envelope, Relay

NUMBER = "#400001"
LINK = "https://cosmetics.invalid/orders/synthetic_link"
RECEIPT_TEXT = f"Order number: {NUMBER}\r\nView order: {LINK}"


def package(tracking, status):
    return (f"Shipment status: {status}\r\nCarrier: Fixture Express\r\n"
            f"Tracking number: {tracking}\r\nTrack package: https://carrier.invalid/track/{tracking}")


def replay(reference):
    relay = Relay()
    alias = relay.allocate(STORE, consent=True, verified=True, extract=True)
    case = Case(STORE, reference)
    messages = [
        ("Order received", "Checkout confirmation: CHECKOUTONLY"),
        (SHIPMENT, package("TEST00000001", "Label created")),
        (RECEIPT, RECEIPT_TEXT),
        (SHIPMENT, package("TEST00000002", "Dispatched")),
    ]
    for n, (subject, body) in enumerate(messages):
        env = Envelope(str(n), alias, STORE.merchant_sender, True, True)
        raw = sample(env.sender, alias, subject=subject, body=body, key=str(n))
        relay.receive(env, raw).attempt("accepted")
        case.consume(relay)
    return case


if __name__ == "__main__":
    for reference in (None, "CHECKOUTONLY"):
        case = replay(reference)
        result = case.snapshot(purchase_resolved=True)
        print({"reference_preserved": case.checkout_reference == reference,
               "merchant_number_matched": result.number == NUMBER,
               "order_link_matched": result.order_url == LINK,
               "packages": len(result.packages)})
