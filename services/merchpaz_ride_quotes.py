"""Read-only ride quotes from T&L supplier E. No private quote references leave this module."""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import datetime
from decimal import Decimal
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from config.platform import DEVELOPMENT, STAGING, TEST, is_deployed, platform_env

SOURCE = "evonet_agenzo"
ORIGIN = "https://agent-dev.agenzo.com"
QUOTE_URL = ORIGIN + "/api/merchant/v1/ride/quote"
# The demonstrated one-way corridor. Never accept arbitrary addresses, coordinates or labels.
PICKUP = {"name": "JFK Terminal 4", "lat": 40.644, "lng": -73.782}
DROPOFF = {"name": "Grand Central Terminal", "lat": 40.7527, "lng": -73.9772}
# Project only recognized vehicle labels. Unstructured seller content is not agent guidance.
CLASSES = frozenset({"Sedan", "Comfort Sedan", "SUV", "MPV-5", "MPV-7", "Van", "Luxury"})
TIMEOUT = 5
MAX_RESPONSE = 128 * 1024
ENV_MIRRORS = (
    "RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME", "APP_ENV", "ENVIRONMENT",
    "NODE_ENV", "DEPLOY_ENV", "ENV",
)
PROJECT_MIRRORS = (
    "GOOGLE_CLOUD_PROJECT", "GCLOUD_PROJECT", "GCP_PROJECT_ID", "GCP_PROJECT",
    "PROJECT_ID", "PIVOTA_PROJECT_ID", "RAILWAY_PROJECT_ID",
)


class RideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    pickup: Literal["JFK_T4"]
    dropoff: Literal["GRAND_CENTRAL_TERMINAL"]
    pickup_time: int = Field(gt=0)
    passenger_count: int = Field(ge=1, le=64)
    luggage_count: int = Field(ge=0, le=128)

    def wire(self) -> dict:
        return {**self.model_dump(), "pickup": PICKUP, "dropoff": DROPOFF}

    def valid_at(self, now: int) -> bool:
        return now < self.pickup_time <= now + 365 * 86400


class Unavailable(Exception):
    """Temporary failure. Never relay provider body, URL or diagnostic text."""


class InvalidReply(Exception):
    """The supplied response cannot be treated as a complete set of options."""


def enabled() -> bool:
    if os.getenv("MERCHPAZ_RIDE_QUOTES_ENABLED") != "1":
        return False
    # A local default or a staging label paired with a production project
    # cannot authorize supplier egress. Respect the shared environment resolver.
    mode = os.getenv("PIVOTA_ENV")
    if mode not in (DEVELOPMENT, TEST, STAGING) or platform_env() != mode:
        return False
    for name in ENV_MIRRORS:
        label = os.getenv(name, "").strip()
        if label and platform_env({"PIVOTA_ENV": label}) != mode:
            return False
    projects = {os.environ[k].strip() for k in PROJECT_MIRRORS if os.getenv(k, "").strip()}
    if projects and projects != {"pivota-staging"}:
        return False
    return not is_deployed() or (mode == STAGING and os.getenv("GOOGLE_CLOUD_PROJECT") == "pivota-staging")


def _key() -> str:
    key = os.getenv("A2A_RAIL_API_KEY", "")
    if (not enabled() or os.getenv("A2A_RAIL_BASE_URL") not in (ORIGIN, ORIGIN + "/")
            or not re.fullmatch(r"[!-~]{1,4096}", key)):
        raise Unavailable
    return key


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _reject_constant(_):
    raise ValueError("invalid number")


def parse_json(body: bytes):
    return json.loads(body.decode("utf-8"), parse_float=Decimal, object_pairs_hook=_unique,
                      parse_constant=_reject_constant)


async def _fetch(query: RideRequest, transport) -> bytes:
    # A single SDK-equivalent read with an immutable origin and path. No cookie jar
    # shared across callers, proxy environment, redirects, order code or retries.
    async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(TIMEOUT, connect=2),
                                 follow_redirects=False, trust_env=False) as client:
        async with client.stream("POST", QUOTE_URL, headers={
            "X-Api-Key": _key(), "Accept-Encoding": "identity",
        }, json=query.wire()) as response:
            if response.status_code != 200:
                raise Unavailable
            if (response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
                    or response.headers.get("content-encoding", "identity").lower() != "identity"):
                raise InvalidReply
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > MAX_RESPONSE:
                    raise InvalidReply
                data.extend(chunk)
            return bytes(data)


def _valid(record: dict, trip: dict) -> bool:
    if not isinstance(record, dict):
        return False
    code = record.get("code")
    if code not in (None, "", "0000") and not (type(code) is int and code == 0):
        return False
    if (record.get("success", True) is not True or record.get("ok", True) is not True
            or record.get("is_airport_transfer", True) is not True
            or record.get("airport_direction", "pickup") != "pickup"
            # Outer trip labels are optional. Check each supplied value and
            # require an explicit USD currency on the price itself in _option.
            or ("market" in record and record["market"] != "US")
            or ("currency" in record and record["currency"] != "USD")
            or record.get("status", "success") not in ("success", "available", "active")
            or any(record.get(k) for k in ("error", "errors", "error_code", "partial", "incomplete",
                                           "degraded", "has_more", "next_cursor", "suppressed_at", "withdrawn_at",
                                           "per_person", "per_passenger", "is_estimate"))
            or any(record.get(k, True) is not True for k in ("available", "serving_eligible", "price_trusted"))):
        return False
    for field, expected in trip.items():
        if field not in record:
            continue
        value = record[field]
        if isinstance(expected, dict):
            if not isinstance(value, dict) or any(str(value.get(k)) != str(v) for k, v in expected.items()):
                return False
        elif type(value) is not int or value != expected:
            return False
    return True


def _expiry(value) -> int:
    if type(value) is int and 0 < value < 253402300800:
        return value
    if isinstance(value, str) and len(value) <= 40:
        deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if deadline.tzinfo is not None:
            return int(deadline.timestamp())
    raise ValueError("invalid expiry")


def _option(row: dict, query: RideRequest, trip: dict, checked_at: int, limit: int, parents: list) -> dict | None:
    price = row.get("price")
    if not _valid(row, trip) or not _valid(price, trip):
        return None
    vehicle = row.get("vehicle_class")
    seats, luggage = row.get("passenger_capacity"), row.get("luggage_capacity")
    if (not isinstance(vehicle, str) or vehicle not in CLASSES
            or type(seats) is not int or not query.passenger_count <= seats <= 64
            or type(luggage) is not int or not query.luggage_count <= luggage <= 128):
        return None
    # The supplier's amount uses major units. Never round, substitute an FX
    # conversion or turn a base quote into a claim about all-inclusive fees.
    amount = str(price.get("amount"))
    if price.get("currency") != "USD" or not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,2})?", amount):
        return None
    minor = int(Decimal(amount) * 100)
    if not minor:
        return None
    try:
        expiries = [_expiry(v["expires_at"]) for v in [*parents, row, price] if "expires_at" in v]
    except (ValueError, OverflowError, OSError):
        return None
    expires_at = min([limit, *expiries])
    if expires_at <= checked_at:
        return None
    return {
        "vehicle_class": vehicle, "passenger_capacity": seats, "luggage_capacity": luggage,
        "amount_minor": minor, "currency": price["currency"], "fees_included": None,
        "expires_at": expires_at, "expiry_source": "supplier" if expires_at in expiries else "local_limit",
    }


def _project(reply: dict, query: RideRequest, started: int, checked_at: int) -> dict:
    trip = query.wire()
    if not _valid(reply, trip):
        raise InvalidReply
    data = reply.get("data", reply)
    if not _valid(data, trip):
        raise InvalidReply
    rows = data.get("vehicle_classes")
    if not isinstance(rows, list) or len(rows) > 100 or not query.valid_at(checked_at):
        raise InvalidReply
    seen = set()
    offers = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("price"), dict):
            continue
        ref = row["price"].get("quote_id")
        if not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", ref):
            continue
        if ref in seen:
            raise InvalidReply
        seen.add(ref)
        offer = _option(row, query, trip, checked_at, min(started + 300, query.pickup_time), [reply, data])
        if offer and offer not in offers:
            offers.append(offer)
    offers.sort(key=lambda v: (v["amount_minor"], -v["expires_at"], v["vehicle_class"]))
    return {
        **query.model_dump(), "source": SOURCE, "environment": "development", "quote_only": True,
        "checked_at": checked_at, "quotes": offers[:5],
    }


async def quote(query: RideRequest, *, transport: httpx.AsyncBaseTransport | None = None):
    started = int(time.time())
    if not query.valid_at(started):
        raise ValueError("invalid pickup time")
    try:
        raw = await asyncio.wait_for(_fetch(query, transport), timeout=TIMEOUT)
    except (httpx.HTTPError, asyncio.TimeoutError):
        raise Unavailable from None
    try:
        reply = parse_json(raw)
    except (ValueError, RecursionError, ArithmeticError):
        raise InvalidReply from None
    return _project(reply, query, started, int(time.time()))
