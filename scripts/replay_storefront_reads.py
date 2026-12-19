"""Offline regression for saved, hash-pinned page bodies. No fetches, customer data or checkout simulation.

Run from the backend root with python -m scripts.replay_storefront_reads. Only
a local fixture pack is accepted. Prices and availability are checked against
the frozen roster, never recovered from it. Treat the output as parser results.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
from pathlib import Path
from unittest.mock import patch

from services.payment_orchestration import product_read, promotion_hints
from services.payment_orchestration.storefront_contract import HTML_LIMIT, unique_pairs, valid_item_id


def load(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique_pairs)


def replay_one(row, capture, folder):
    public_id = row["id"]
    if row["url"] != capture["url"] or capture.get("requested_id", row["variant_id"]) != row["variant_id"]:
        raise ValueError(f"{public_id} identity changed")
    digest = capture["body_sha256"]
    if not digest:
        return {"id": public_id, "status": "missing", "offers": []}
    filename = folder / (public_id + ".html")
    if filename.stat().st_size > HTML_LIMIT:
        with filename.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"{public_id} hash mismatch")
        return {"id": public_id, "body_sha256": digest, "status": "store_response_too_large", "offers": []}
    body = filename.read_bytes()
    if sha256(body).hexdigest() != digest:
        raise ValueError(f"{public_id} hash mismatch")
    when = datetime.fromisoformat(capture["checked_utc"])
    if when.tzinfo is None:
        raise ValueError(f"{public_id} unzoned timestamp")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return when.astimezone(tz or timezone.utc)

    result = {"id": public_id, "body_sha256": digest, "checked_utc": capture["checked_utc"]}
    url, sku = row["url"], row["variant_id"]
    with ExitStack() as clocks:
        for module in (getattr(product_read, "read_money", None), promotion_hints):
            if module and hasattr(module, "datetime"):
                clocks.enter_context(patch.object(module, "datetime", Clock))
        # Run the two parsers independently. This intentionally measures hint
        # coverage even on pages ineligible for an actual fresh agent result.
        result["offers"] = promotion_hints.extract(body, "USD", "US", product_url=url, variant_id=sku)
        try:
            facts = product_read.page_facts(body, url, sku)
        except product_read._PARSE_ERRORS as exc:
            result["status"] = getattr(exc, "code", "product_metadata_invalid")
        else:
            if facts.item != sku or facts.minor != row["price_minor"] or facts.available is not row["available"]:
                raise ValueError(f"{public_id} ID, price or stock mismatch")
            result.update(status="parsed", price_minor=facts.minor, available=facts.available)
    if row.get("label") == "negative" and result["offers"]:
        raise ValueError(f"{public_id} negative control returned an offer")
    return result


def replay(roster, evidence, folder):
    ids = [f"P{i:02d}" for i in range(1, 151)]
    if (list(r["id"] for r in roster) != ids or sorted(evidence) != sorted(ids)
            or len({r["url"] for r in roster}) != len(ids)):
        raise ValueError("Need the complete ordered 150-product roster and matching evidence")
    for row in roster:
        if (row["currency"] != "USD" or row["market"] != "US" or row["quantity"] != 1
                or not valid_item_id(row["variant_id"])):
            raise ValueError("Unexpected roster selection")
    return [replay_one(row, evidence[row["id"]], folder) for row in roster]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("roster", "evidence", "bodies", "--expect"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    results = replay(load(args.roster), load(args.evidence), args.bodies)
    if args.expect and results != load(args.expect):
        raise SystemExit("Replay differs from the reviewed case results")
    print(json.dumps(results, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
