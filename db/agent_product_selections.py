"""Product selections started by a partner agent from a product URL (migration 325).

One row per (agent, buyer, client_reference): the agent's retry-safe handle for "this buyer is choosing a variant of
this product". The row is the selection's only state. The gateway page reads and writes it through the backend and
keeps none of its own, so any number of gateway instances serve the same selection.

Rules the code keeps (the migration's CHECKs keep the ones a database can):
- Every write is a compare-and-set on `version` and on the phases the transition starts from, and has one winner. The two
  writes that come from the chat (`choose_in_chat`, `close_for_product`) hold no version: they start only from the phases
  before the buyer's approval, in one statement, and raise it, so a page that acts on what it showed loses to them.
- Phases move only along `_TRANSITIONS`. `closed` is final.
- `idempotency_key` is minted once, at insert, and never changes. Opening the purchase reuses it, so a retry after a
  lost answer (or a crash between the CAS to `starting` and the purchase call) replays the same purchase instead of
  opening a second one. That is why `starting -> starting` is allowed: it is the retry, not a new attempt.
- The approval (variant, unit price, display hash, time) is written on each move from `verified` to `starting`, never
  by the `starting -> starting` retry. A re-approve after `review_required` rewrites it under the SAME key; the route
  moves a row to `review_required` only once the key row proves that key opened nothing
  (routes/agent_product_selections._definite_refusal), so the rewritten approval can never sit beside a purchase.
- A purchase the row's key opened is recorded (`-> started`) from any phase the row may have moved to while it was
  opening (`starting`, `review_required`, `choosing`, `verified`), and past `expires_at` too: the purchase is real.
- No buyer contact is ever stored: `data` refuses contact-shaped keys, and is cleared 72 hours after expiry.

Callers supply server time in whole Unix seconds. Callers derive `agent_user_ref_hash` from the verified buyer token; this
module never sees the token.
"""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path
from typing import Any, Iterable, Mapping

from db.database import database

TABLE = "agent_product_selections"

PHASES = ("choosing", "verified", "starting", "started", "review_required", "closed")
# from -> allowed to. A move to the same phase is a draft or re-quote (choosing/verified) or the open retry (starting).
_TRANSITIONS: dict[str, frozenset[str]] = {
    "choosing": frozenset({"choosing", "verified", "started", "closed"}),
    "verified": frozenset({"choosing", "verified", "starting", "started", "closed"}),
    "starting": frozenset({"starting", "started", "review_required"}),
    "started": frozenset({"closed"}),
    "review_required": frozenset({"choosing", "started", "closed"}),
    "closed": frozenset(),
}
# Columns a transition may set, besides phase/version/updated_at. Everything else is fixed at insert.
_WRITABLE = frozenset({"data", "offer_expires_at", "approval", "purchase_id"})

#: Clear `data` this long after a selection expires; delete rows that never opened a purchase at the same time.
RETENTION_SECONDS = 72 * 3600
MAX_DATA_BYTES = 64 * 1024
MAX_LIFETIME_SECONDS = 7 * 24 * 3600

_ID = re.compile(r"sel_[0-9a-f]{24}")
_AGENT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")
#: THE agent-id rule of the selection routes and this ledger (ids are minted `agent_<hex>`, db/agents.py); the gateway's
#: selection token (src/selection/token.js AGENT_RE) carries the same rule.
AGENT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}\Z")
_HASH = re.compile(r"[0-9a-f]{64}")
_CLIENT_REF = re.compile(r"[!-~]{1,128}")
_USER_REF = re.compile(r"usr_[A-Za-z0-9_-]{8,64}")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_PRODUCT_URL = re.compile(r"https://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})/products/[a-z0-9_-]{1,255}")
_VARIANT = re.compile(r"[1-9][0-9]{0,19}")
#: The id the create answered (the A2A rail id, as start_purchase gives it and get_order reads it), or a parent id.
_PURCHASE = re.compile(r"(?:ap|pp)_[0-9a-f]{24}")
# Keys that would put buyer contact data in `data`. Matched case-insensitively at any depth.
_CONTACT_KEYS = frozenset({
    "email", "customer_email", "buyer_email", "phone", "phone_number", "address", "shipping_address",
    "billing_address", "address1", "address2", "postal_code", "zip", "first_name", "last_name", "full_name",
})


async def ensure_schema() -> None:
    """Test fixture only. Production uses the separately approved migration."""
    from db.sql_migrations import split_statements

    source = Path(__file__).with_name("migrations") / "325_agent_product_selections.sql.disabled"
    wanted = ("CREATE TABLE IF NOT EXISTS public.agent_product_selections",
              "CREATE INDEX IF NOT EXISTS agent_product_selections_expires_at_idx")
    for sql in split_statements(source.read_text(encoding="utf-8")):
        if any(w in sql for w in wanted):
            await database.execute(sql.replace("public.agent_product_selections", TABLE))


def _time(value: Any) -> bool:
    return type(value) is int and 0 < value < 2**53


def _str(value: Any, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _contact_free(value: Any, depth: int = 0) -> bool:
    if depth > 12:
        return False
    if isinstance(value, Mapping):
        return all(type(k) is str and k.lower() not in _CONTACT_KEYS and _contact_free(v, depth + 1)
                   for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return all(_contact_free(v, depth + 1) for v in value)
    return value is None or type(value) in (str, int, float, bool)


def encode_data(data: Mapping[str, Any] | None) -> str | None:
    """Serialize a snapshot for storage, or raise ValueError if it is not plain, small and contact-free."""
    if data is None:
        return None
    if not isinstance(data, Mapping) or not _contact_free(data):
        raise ValueError("selection data must be a plain mapping with no buyer contact")
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if len(text.encode("utf-8")) > MAX_DATA_BYTES:
        raise ValueError("selection data too large")
    return text


def _row(row: Any) -> dict | None:
    if row is None:
        return None
    out = dict(row)
    raw = out.get("data")
    out["data"] = json.loads(raw) if raw else None
    return out


_INSERT = f"""
    INSERT INTO {TABLE} (
        selection_id, agent_id, agent_user_ref_hash, client_reference, gateway_user_ref, merchant_domain, product_url,
        suggested_variant_id, phase, version, data, idempotency_key, created_at, updated_at, expires_at
    ) VALUES (
        :selection_id, :agent_id, :agent_user_ref_hash, :client_reference, :gateway_user_ref, :merchant_domain, :product_url,
        :suggested_variant_id, 'choosing', 1, :data, :idempotency_key, :now, :now, :expires_at
    ) ON CONFLICT DO NOTHING RETURNING *
"""
_BY_CLIENT_REF = f"""
    SELECT * FROM {TABLE}
     WHERE agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash AND client_reference = :client_reference
"""


async def open_or_get(
    *, agent_id: str, agent_user_ref_hash: str, client_reference: str, gateway_user_ref: str, merchant_domain: str,
    product_url: str, suggested_variant_id: str | None, now: int, expires_at: int,
    data: Mapping[str, Any] | None = None,
) -> tuple[str, dict] | None:
    """Create the selection, or return the one this (agent, buyer, client_reference) already has.

    Returns ("created", row), ("existing", row) when the same product was asked for again, or ("conflict", row)
    when the client_reference already names a different product URL. None when an argument is malformed.
    A replay never refreshes, extends or reopens the existing row.
    """
    host = _PRODUCT_URL.fullmatch(product_url).group(1) if _str(product_url, _PRODUCT_URL) else None
    if not (_str(agent_id, _AGENT) and _str(agent_user_ref_hash, _HASH) and _str(client_reference, _CLIENT_REF)
            and _str(gateway_user_ref, _USER_REF) and _str(merchant_domain, _HOST) and host is not None
            and len(product_url) <= 512 and host.removeprefix("www.") == merchant_domain.removeprefix("www.")
            and (suggested_variant_id is None or _str(suggested_variant_id, _VARIANT))
            and _time(now) and _time(expires_at) and now < expires_at <= now + MAX_LIFETIME_SECONDS):
        return None
    try:
        encoded = encode_data(data)
    except ValueError:
        return None
    scope = dict(agent_id=agent_id, agent_user_ref_hash=agent_user_ref_hash, client_reference=client_reference)
    row = await database.fetch_one(_INSERT, {
        **scope, "selection_id": "sel_" + secrets.token_hex(12), "gateway_user_ref": gateway_user_ref,
        "merchant_domain": merchant_domain, "product_url": product_url, "suggested_variant_id": suggested_variant_id,
        "data": encoded, "idempotency_key": "psk_" + secrets.token_hex(18), "now": now, "expires_at": expires_at,
    })
    if row is not None:
        return "created", _row(row)
    existing = _row(await database.fetch_one(_BY_CLIENT_REF, scope))
    if existing is None:
        # Lost to a concurrent insert on another unique key (a random id or key collision): not this caller's row.
        return None
    return ("existing" if existing["product_url"] == product_url else "conflict"), existing


_READ = f"SELECT * FROM {TABLE} WHERE selection_id = :selection_id AND agent_id = :agent_id"


async def read(*, selection_id: str, agent_id: str) -> dict | None:
    """Read one selection, scoped to the agent that created it. Another agent's id reads as missing."""
    if not (_str(selection_id, _ID) and _str(agent_id, _AGENT)):
        return None
    return _row(await database.fetch_one(_READ, {"selection_id": selection_id, "agent_id": agent_id}))


async def read_for_owner(*, agent_id: str, agent_user_ref_hash: str, client_reference: str) -> dict | None:
    if not (_str(agent_id, _AGENT) and _str(agent_user_ref_hash, _HASH) and _str(client_reference, _CLIENT_REF)):
        return None
    return _row(await database.fetch_one(_BY_CLIENT_REF, dict(
        agent_id=agent_id, agent_user_ref_hash=agent_user_ref_hash, client_reference=client_reference)))


def _approval(value: Any) -> dict | None:
    if not isinstance(value, Mapping) or set(value) != {"variant_id", "unit_minor", "display_hash"}:
        return None
    variant, unit, digest = value["variant_id"], value["unit_minor"], value["display_hash"]
    if not (_str(variant, _VARIANT) and type(unit) is int and 0 < unit < 2**53 and _str(digest, _HASH)):
        return None
    return {"approved_variant_id": variant, "approved_unit_minor": unit, "display_hash": digest}


async def advance(
    *, selection_id: str, agent_id: str, expected_version: int, to_phase: str, now: int,
    from_phases: Iterable[str] | None = None, **changes: Any,
) -> dict | None:
    """Compare-and-set one transition. Returns the new row, or None if it lost, was not allowed or was malformed.

    `from_phases` narrows where the move may start (default: every phase `to_phase` is reachable from). Allowed
    `changes`: data (mapping or None), offer_expires_at (int or None), approval ({variant_id, unit_minor,
    display_hash}, only on the move into `starting` from `verified`), purchase_id (only on the move to `started`).
    A selection past `expires_at` takes only `closed` and `started` (the purchase exists), and a `starting` one may
    still finish.
    """
    if not (_str(selection_id, _ID) and _str(agent_id, _AGENT) and type(expected_version) is int
            and expected_version >= 1 and to_phase in _TRANSITIONS and _time(now) and set(changes) <= _WRITABLE):
        return None
    sources = {p for p, targets in _TRANSITIONS.items() if to_phase in targets}
    if from_phases is not None:
        wanted = set(from_phases)
        if not wanted <= set(PHASES):
            return None
        sources &= wanted
    if "approval" in changes:
        # Written once: only on verified -> starting, never by the starting -> starting retry.
        sources &= {"verified"}
        if to_phase != "starting":
            return None
    elif to_phase == "starting":
        sources &= {"starting"}
    if "purchase_id" in changes and to_phase != "started":
        return None
    if to_phase == "started" and not _str(changes.get("purchase_id"), _PURCHASE):
        return None
    if not sources:
        return None

    sets = ["phase = :to_phase", "version = version + 1", "updated_at = :now"]
    params: dict[str, Any] = {"selection_id": selection_id, "agent_id": agent_id, "version": expected_version,
                              "to_phase": to_phase, "now": now}
    if "data" in changes:
        try:
            params["data"] = encode_data(changes["data"])
        except ValueError:
            return None
        sets.append("data = :data")
    if "offer_expires_at" in changes:
        offer = changes["offer_expires_at"]
        if offer is not None and not _time(offer):
            return None
        params["offer_expires_at"] = offer
        sets.append("offer_expires_at = :offer_expires_at")
    if "approval" in changes:
        approval = _approval(changes["approval"])
        if approval is None:
            return None
        params.update(approval, approved_at=now)
        sets += ["approved_variant_id = :approved_variant_id", "approved_unit_minor = :approved_unit_minor",
                 "display_hash = :display_hash", "approved_at = :approved_at"]
    if "purchase_id" in changes:
        params["purchase_id"] = changes["purchase_id"]
        sets.append("purchase_id = :purchase_id")

    # Phase names come from the fixed tuple above, never from the caller's text.
    source_list = ", ".join(f"'{p}'" for p in PHASES if p in sources)
    live = "" if to_phase in ("closed", "started") or sources <= {"starting", "started"} else " AND :now < expires_at"
    if to_phase == "started":
        live += " AND approved_at IS NOT NULL"  # only a row that was approved can have opened a purchase
    sql = (f"UPDATE {TABLE} SET {', '.join(sets)}"
           f" WHERE selection_id = :selection_id AND agent_id = :agent_id AND version = :version"
           f" AND phase IN ({source_list}){live} RETURNING *")
    return _row(await database.fetch_one(sql, params))


_BEFORE_APPROVAL = "phase IN ('choosing', 'verified', 'review_required')"
_CHOOSE_IN_CHAT = f"""
    UPDATE {TABLE}
       SET suggested_variant_id = :variant_id, phase = 'choosing', data = :data, offer_expires_at = NULL,
           version = version + 1, updated_at = :now
     WHERE selection_id = :selection_id AND agent_id = :agent_id AND {_BEFORE_APPROVAL} AND :now < expires_at
       AND (suggested_variant_id IS NULL OR suggested_variant_id <> :variant_id)
    RETURNING *
"""
_CLOSE_FOR_PRODUCT = f"""
    UPDATE {TABLE}
       SET phase = 'closed', data = :data, offer_expires_at = NULL, version = version + 1, updated_at = :now
     WHERE agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
       AND product_url IN (:product_url, :product_url_www) AND {_BEFORE_APPROVAL}
    RETURNING selection_id
"""
#: What the page is told (the gateway's src/selection/router.js). The suggested option is the buyer's own word from the chat,
#: not only the shared link's; the buyer's first pick on the page replaces it, as it replaces all of `data`.
CHOSEN_IN_CHAT = {"chosen_in_chat": True}
#: The chat opened the purchase, so the page can say where the buyer goes on.
CLOSED_IN_CHAT = {"closed_by": "chat"}


async def choose_in_chat(*, selection_id: str, agent_id: str, variant_id: str, now: int) -> dict | None:
    """The option the buyer named in the chat, on an open selection: the page's picks and quote go, and it is suggested.
    None when it is suggested already, the row is past the choice or expired, or an argument is malformed."""
    if not (_str(selection_id, _ID) and _str(agent_id, _AGENT) and _str(variant_id, _VARIANT) and _time(now)):
        return None
    return _row(await database.fetch_one(_CHOOSE_IN_CHAT, {
        "selection_id": selection_id, "agent_id": agent_id, "variant_id": variant_id, "now": now,
        "data": encode_data(CHOSEN_IN_CHAT)}))


async def close_for_product(*, agent_id: str, agent_user_ref_hash: str, host: str, handle: str, now: int) -> int:
    """Close this buyer's selections of one product that they have not approved. `host` without its `www.`."""
    url = f"https://{host}/products/{handle}"
    if not (_str(agent_id, _AGENT) and _str(agent_user_ref_hash, _HASH) and _str(url, _PRODUCT_URL) and _time(now)):
        return 0
    return len(await database.fetch_all(_CLOSE_FOR_PRODUCT, {
        "agent_id": agent_id, "agent_user_ref_hash": agent_user_ref_hash, "product_url": url,
        "product_url_www": f"https://www.{host}/products/{handle}", "data": encode_data(CLOSED_IN_CHAT), "now": now}))


_CLEAR_DATA = f"""
    UPDATE {TABLE} SET data = NULL
     WHERE data IS NOT NULL AND expires_at <= :cutoff AND phase NOT IN ('starting')
"""
_DELETE_UNUSED = f"""
    DELETE FROM {TABLE}
     WHERE purchase_id IS NULL AND expires_at <= :cutoff AND phase NOT IN ('starting')
"""


async def purge(*, now: int) -> dict[str, int]:
    """Clear snapshots and delete never-used rows RETENTION_SECONDS after expiry.

    A row that opened a purchase keeps its non-contact columns (the link from the agent's client_reference to the
    purchase). A row stuck in `starting` is left for the open retry to settle, never deleted under it.
    """
    if not _time(now):
        raise ValueError("now must be whole Unix seconds")
    cutoff = now - RETENTION_SECONDS
    async with database.transaction():
        deleted = await database.fetch_all(_DELETE_UNUSED + " RETURNING selection_id", {"cutoff": cutoff})
        cleared = await database.fetch_all(_CLEAR_DATA + " RETURNING selection_id", {"cutoff": cutoff})
    return {"deleted": len(deleted), "cleared": len(cleared)}
