"""The live total check's P0 measurement, probe A: a WooCommerce store's landed total from its Store API
guest cart (services/woo_store_api_cart_quote.py), for Pivota's own short store list and a test
address. One-off, run from a Cloud Run job on the crawl egress; never from a laptop.

    python -m jobs.live_total_p0_measure --plan                 # contacts no store; gate not needed
    python -m jobs.live_total_p0_measure --quantity 1           # one guest cart per store
    python -m jobs.live_total_p0_measure --quantity 2 --only H  # one store

INPUTS, all from the job's environment (the run kit sets them; nothing is read from a database):
  LIVE_TOTAL_P0_ENABLED       1/true/yes/on, or the run prints LIVE_TOTAL_P0_DISABLED and exits 0
                              having contacted nobody (`--plan` does not need it).
  LIVE_TOTAL_P0_WOO_TARGETS   JSON list of {"host": "...", "product_id": "123"}, at most MAX_TARGETS.
  LIVE_TOTAL_P0_ADDRESS       JSON {"country","state","postcode","city"[,"address_1"]}: the run's TEST
                              address, never a buyer's. It is never printed.

WHAT IT DOES per store: robots.txt must allow the four Store API paths for our declared crawler (the
product token inside the declared User-Agent, as the Woo proof job matches it), the crawl pacer's slot
is taken, then ONE quote: at most 3 + MAX_PACKAGES + 1 requests and one guest cart. Stores are asked one at a time,
`STORE_GAP_S` apart. It never places an order: the quote module cannot send anything but its four
cart paths.

OUTPUT, one line each, JSON after the tag (no address, no header value, no cookie):
  LIVE_TOTAL_P0_PLAN  {"targets": n, "quantity": q, "max_requests": n*6, "hosts": [...]}
  LIVE_TOTAL_P0_WOO   the quote record (services.woo_store_api_cart_quote.WooCartQuote.as_line), or
                      {"host", "skipped": "robots" | "paced"}
  LIVE_TOTAL_P0_DONE  {"asked": n, "read": n, "skipped": n}
Exit 0 when the run finished (whatever the stores answered), 2 on bad input.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from services import crawl_identity, crawl_politeness
from services import woo_store_api_cart_quote as woo_quote

GATE_ENV = "LIVE_TOTAL_P0_ENABLED"
TARGETS_ENV = "LIVE_TOTAL_P0_WOO_TARGETS"
ADDRESS_ENV = "LIVE_TOTAL_P0_ADDRESS"
MAX_TARGETS = 3
QUANTITIES = (1, 2)
STORE_GAP_S = 60.0
POLITE_MAX_WAIT_S = 30.0
ROBOTS_PATHS = (woo_quote.CART_PATH, woo_quote.ADD_ITEM_PATH, woo_quote.UPDATE_CUSTOMER_PATH, woo_quote.SELECT_RATE_PATH)
_TRUTHY = {"1", "true", "yes", "on"}
#: The FULL declared User-Agent, as the requests send it. crawl_politeness derives the robots.txt names
#: from it (PivotaAgent, and the legacy PivotaBot), so a group naming either binds.
ROBOTS_USER_AGENT = crawl_identity.DECLARED_USER_AGENT


class InputError(ValueError):
    pass


def gate_on(env: Optional[Dict[str, str]] = None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(GATE_ENV) or "").strip().lower() in _TRUTHY


def read_targets(raw: Optional[str]) -> List[Dict[str, str]]:
    try:
        data = json.loads(raw or "")
    except ValueError as exc:
        raise InputError(f"{TARGETS_ENV} is not JSON") from exc
    if not isinstance(data, list) or not 1 <= len(data) <= MAX_TARGETS:
        raise InputError(f"{TARGETS_ENV} must list 1..{MAX_TARGETS} stores")
    out, seen = [], set()
    for item in data:
        if not isinstance(item, dict) or set(item) != {"host", "product_id"}:
            raise InputError(f"{TARGETS_ENV}: each entry is exactly {{host, product_id}}")
        host, pid = item["host"], item["product_id"]
        if woo_quote.input_refusal(host, pid, 1, {"country": "US", "state": "x", "postcode": "x", "city": "x"}):
            raise InputError(f"{TARGETS_ENV}: bad host or product_id")
        if host in seen:
            raise InputError(f"{TARGETS_ENV}: {host} listed twice")
        seen.add(host)
        out.append({"host": host, "product_id": pid})
    return out


def read_address(raw: Optional[str]) -> Dict[str, str]:
    try:
        data = json.loads(raw or "")
    except ValueError as exc:
        raise InputError(f"{ADDRESS_ENV} is not JSON") from exc
    allowed = {"country", "state", "postcode", "city", "address_1"}
    if not isinstance(data, dict) or not set(data) <= allowed:
        raise InputError(f"{ADDRESS_ENV} holds only {sorted(allowed)}")
    if woo_quote.input_refusal("example.com", "1", 1, data):
        raise InputError(f"{ADDRESS_ENV} needs country (2 letters), state, postcode and city")
    return {k: str(v) for k, v in data.items()}


def _emit(tag: str, payload: Dict[str, Any]) -> None:
    print(f"{tag} {json.dumps(payload, separators=(',', ':'), sort_keys=True)}", flush=True)


async def _robots_ok(host: str) -> bool:
    for path in ROBOTS_PATHS:
        if not await crawl_politeness.robots_allows(f"https://{host}{path}", user_agent=ROBOTS_USER_AGENT):
            return False
    return True


async def run(targets: Sequence[Dict[str, str]], address: Dict[str, str], quantity: int, *,
              gap_s: Optional[float] = None, quote_fn=None) -> Tuple[int, int, int]:
    quote_fn = quote_fn or woo_quote.quote
    gap_s = STORE_GAP_S if gap_s is None else gap_s
    asked = read = skipped = 0
    for index, target in enumerate(targets):
        if index:
            await asyncio.sleep(gap_s)
        host = target["host"]
        if not await _robots_ok(host):
            skipped += 1
            _emit("LIVE_TOTAL_P0_WOO", {"host": host, "skipped": "robots"})
            continue
        try:
            await crawl_politeness.await_slot(f"https://{host}{woo_quote.CART_PATH}", user_agent=ROBOTS_USER_AGENT,
                                              max_wait=POLITE_MAX_WAIT_S)
        except crawl_politeness.CrawlPaced:
            skipped += 1
            _emit("LIVE_TOTAL_P0_WOO", {"host": host, "skipped": "paced"})
            continue
        asked += 1
        result = await quote_fn(host, target["product_id"], quantity, address)
        if result.code is None:
            read += 1
        _emit("LIVE_TOTAL_P0_WOO", result.as_line())
    return asked, read, skipped


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="jobs.live_total_p0_measure")
    parser.add_argument("--plan", action="store_true", help="print the plan and contact no store")
    parser.add_argument("--quantity", type=int, default=1, choices=QUANTITIES)
    parser.add_argument("--only", default=None, help="one host from the targets")
    args = parser.parse_args(argv)
    try:
        targets = read_targets(os.environ.get(TARGETS_ENV))
        address = read_address(os.environ.get(ADDRESS_ENV))
    except InputError as exc:
        print(f"LIVE_TOTAL_P0_INPUT_ERROR {exc}", file=sys.stderr)
        return 2
    if args.only is not None:
        targets = [t for t in targets if t["host"] == args.only]
        if not targets:
            print("LIVE_TOTAL_P0_INPUT_ERROR --only names no target", file=sys.stderr)
            return 2
    _emit("LIVE_TOTAL_P0_PLAN", {"targets": len(targets), "quantity": args.quantity,
                                 "max_requests": len(targets) * (3 + woo_quote.MAX_PACKAGES + 1),
                                 "hosts": [t["host"] for t in targets]})
    if args.plan:
        return 0
    if not gate_on():
        print("LIVE_TOTAL_P0_DISABLED", flush=True)
        return 0
    asked, read, skipped = asyncio.run(run(targets, address, args.quantity))
    _emit("LIVE_TOTAL_P0_DONE", {"asked": asked, "read": read, "skipped": skipped})
    return 0


if __name__ == "__main__":
    sys.exit(main())
