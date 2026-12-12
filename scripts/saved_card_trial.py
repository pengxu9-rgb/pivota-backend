"""Isolated US Shopping Agent rehearsal. Run with python -m scripts.saved_card_trial.

No production router, database, credentials or merchant transport. The loopback
client represents a synthetic buyer and cannot authorize any real operation.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, HTTPServer

from services.payment_orchestration.saved_card_review import ReviewFacts, check_review, review_digest

_SAMPLE = "https://store.example/products/new-shade?variant=89001234567890"
_SCENARIOS = ("success", "challenge", "changed", "declined", "hold")
_LIMIT = 128
_MAX_BYTES = 4096
_DISPLAY = (
    "merchant", "product_name", "variant_title", "quantity", "unit_minor",
    "shipping_minor", "tax_minor", "total_minor", "currency", "network",
    "last4", "ship_to", "expires_at",
)


def _valid(data: object) -> bool:
    if not isinstance(data, dict) or any(type(v) is not str for v in data.values()):
        return False
    if not re.fullmatch("[0-9a-f]{64}", data.get("owner", "")):
        return False
    op = data.get("op")
    if op == "status":
        return data.keys() == {"op", "owner"}
    if op == "prepare":
        return (
            data.keys() == {"owner", "op", "entry", "scenario", "product_url"}
            and data["scenario"] in _SCENARIOS
            and data["entry"] in ("link", "catalog")
            and data["product_url"] == _SAMPLE
        )
    return (
        op in ("confirm", "verify", "cancel")
        and data.keys() == {"owner", "op", "review_id"}
        and re.fullmatch("[0-9a-f]{32}", data["review_id"]) is not None
    )


@dataclass(repr=False)
class _Review:
    review_id: str
    entry: str
    scenario: str
    shown: ReviewFacts
    current: ReviewFacts
    digest: str
    state: str = "review"
    confirmations: int = 0
    dispatches: int = 0

    def view(self):
        # Never project a digest, buyer identity, card handle or changed quote.
        return dict(
            state=self.state, review_id=self.review_id, scenario=self.scenario,
            entry=self.entry, **{k: getattr(self.shown, k) for k in _DISPLAY},
        )

    def advance(self, op: str, key: bytes, now: int):
        if now >= self.shown.expires_at:
            self.state = "expired"
            return
        if op == "cancel":
            self.state = "cancelled"
            return
        if self.scenario == "changed":
            self.current = replace(self.current, shipping_minor=200, total_minor=5249)
        result = check_review(self.current, secret=key, expected_digest=self.digest, now=now)
        if result != "match":
            self.state = result
            return
        if op == "confirm":
            self.confirmations += 1
            if self.scenario == "challenge":
                self.state = "challenge"
                return
        # Synthetic outcomes only. A payment without a store receipt remains held.
        self.dispatches += 1
        self.state = {"declined": "declined", "hold": "held"}.get(self.scenario, "completed")


class Trial:
    """Test-only single-use reviews. Stop the server to discard all sessions."""

    def __init__(self):
        self._key = secrets.token_bytes(32)
        self._reviews: dict[str, _Review] = {}
        self._lock = threading.Lock()

    def _prepare(self, data, now):
        ticket = secrets.token_hex(16)
        facts = ReviewFacts(
            agent_id="shopping-agent", buyer_ref=data["owner"], purchase_id="trial_" + ticket,
            merchant="store.example", offer_id="offer_blue", sku="89001234567890",
            card_handle="card_" + secrets.token_hex(16), shipping_ref="addr_v1",
            quote_id="quote_" + ticket, currency="USD", product_name="New Shade",
            variant_title="Blue", network="Visa", last4="4242",
            ship_to="77 Needle Lane, Needleton, TX 78799", price_source="merchant_quote",
            provider="evonet", quantity=2, unit_minor=2325, shipping_minor=100,
            tax_minor=399, total_minor=5149, expires_at=now + 300,
        )
        return _Review(ticket, data["entry"], data["scenario"], facts, facts, review_digest(facts, secret=self._key))

    def command(self, data):
        if not _valid(data):
            return 400, {}
        owner, op = data["owner"], data["op"]
        with self._lock:
            now = int(time.time())
            row = self._reviews.get(owner)
            if op == "status":
                if row is None:
                    return 200, {"state": "idle"}
                if row.state in ("review", "challenge") and now >= row.shown.expires_at:
                    row.state = "expired"
            elif op == "prepare":
                # Never evict a terminal record to make room for a replay.
                if row is not None or len(self._reviews) >= _LIMIT:
                    return 409, {}
                row = self._reviews[owner] = self._prepare(data, now)
            else:
                if not row or not hmac.compare_digest(data["review_id"], row.review_id):
                    return 409, {}
                allowed = {"review": ("confirm", "cancel"), "challenge": ("verify", "cancel")}
                if op not in allowed.get(row.state, ()):
                    return 409, {}
                row.advance(op, self._key, now)
            return 200, row.view()


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def create_server(env):
    secret = env.get("PSA_TRIAL_SECRET", "")
    port = env.get("PSA_TRIAL_PORT", "")
    if not (
        env.get("PIVOTA_ENV") == "test" and env.get("PSA_SAVED_CARD_TRIAL") == "1"
        and re.fullmatch("[0-9a-f]{64}", secret)
        and re.fullmatch("[1-9][0-9]{3,4}", port) and 1024 <= int(port) <= 65535
    ):
        raise ValueError("Local saved-card trial configuration required")
    trial = Trial()

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def reply(self, status, body):
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def send_error(self, code, message=None, explain=None):
            self.reply(code, {})

        def do_POST(self):
            headers = self.headers
            if self.path != "/saved-card" or self.requestline.split()[1] != "/saved-card":
                return self.reply(404, {})
            if (
                self.client_address[0] != "127.0.0.1"
                or headers.get_all("Host") != ["127.0.0.1:" + port]
                or "Origin" in headers
                or len(headers.get_all("Authorization", [])) != 1
                or not hmac.compare_digest(headers["Authorization"].encode("latin1"), b"Bearer " + secret.encode())
            ):
                return self.reply(403, {})
            length = headers.get("Content-Length", "")
            if (
                headers.get_all("Content-Type") != ["application/json"]
                or "Transfer-Encoding" in headers
                or headers.get_all("Content-Length") != [length]
                or not re.fullmatch("[1-9][0-9]{0,3}", length) or int(length) > _MAX_BYTES
            ):
                return self.reply(400, {})
            try:
                raw = self.rfile.read(int(length))
                if len(raw) != int(length):
                    return self.reply(400, {})
                data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
            except (ValueError, RecursionError):
                return self.reply(400, {})
            self.reply(*trial.command(data))

    return HTTPServer(("127.0.0.1", int(port)), Handler)


if __name__ == "__main__":
    with create_server(os.environ) as server:
        print("READY", flush=True)
        server.serve_forever()
