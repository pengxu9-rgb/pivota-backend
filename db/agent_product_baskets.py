"""Baskets started by a partner agent: products from up to 5 stores, one buyer approval (migration 327, ADR-035 D7).

One `agent_product_baskets` row per (agent, buyer, client_reference), and one `agent_product_basket_stores` row per
store in it. The rows are the basket's only state: the gateway page keeps none.

What the basket records, and what it does not:
- It records what the buyer approved, once: a digest of every line, the display hash, each store's limit, their
  total, the consent version and the time. That approval is the only thing that lets a store be placed.
- It records, per store, the purchase opened under that approval and how it ended. It holds no money, card or
  token data. Each store's purchase, its rail and its gates still decide whether anything is charged.

Rules the code keeps (the migration's CHECKs keep the ones a database can):
- Every write is a compare-and-set on `version` (the basket's, or the store's) and on the phases or states it
  starts from, and has one winner.
- The basket moves only along `_PHASES`; a store only along `_STATES`. `closed`, and a store's placed, failed
  and skipped, are final.
- The approval is written once, on ready -> approved, in one transaction with every store's limit. The total is
  the sum of the limits. A store left out of the approval must already be skipped.
- A store's `idempotency_key` is minted at insert and never changes, so opening its purchase after a lost answer
  replays the same purchase.
- A store is placed only within APPROVAL_SECONDS of its limit's approval. A paused store (its total came back above
  its limit) records what it asked (`asked_minor`) and takes a new limit only through its own approval, at least
  that amount, which restarts its window.
- No buyer contact is ever stored: `data` refuses contact-shaped keys, and is cleared 72 hours after expiry.

Callers supply server time in whole Unix seconds and derive `agent_user_ref_hash` from the verified buyer token.
"""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from db.agent_product_selections import _contact_free
from db.database import IS_POSTGRES, database

TABLE = "agent_product_baskets"
STORES = "agent_product_basket_stores"
PROOFS = "agent_product_basket_proofs"

MAX_STORES = 5
#: The buyer's approval is usable this long (owner decision, 2026-12-15).
APPROVAL_SECONDS = 30 * 60
RETENTION_SECONDS = 72 * 3600
MAX_DATA_BYTES = 256 * 1024
MAX_LIFETIME_SECONDS = 7 * 24 * 3600

PHASES = ("choosing", "ready", "approved", "placing", "finished", "closed")
# ready -> approved only through approve(), which writes the approval.
_PHASES: dict[str, frozenset[str]] = {
    "choosing": frozenset({"choosing", "ready", "closed"}),
    "ready": frozenset({"choosing", "ready", "approved", "closed"}),
    "approved": frozenset({"placing", "finished"}),
    "placing": frozenset({"placing", "finished"}),
    "finished": frozenset({"closed"}),
    "closed": frozenset(),
}
STATES = ("pending", "approved", "placing", "placed", "paused", "failed", "skipped")
# pending -> approved only through approve(); paused -> approved only with a new limit (reapprove_store()).
_STATES: dict[str, frozenset[str]] = {
    "pending": frozenset({"approved", "skipped"}),
    "approved": frozenset({"placing", "skipped"}),
    "placing": frozenset({"placed", "failed", "paused"}),
    "paused": frozenset({"approved", "skipped"}),
    "placed": frozenset(),
    "failed": frozenset(),
    "skipped": frozenset(),
}
FINAL_STATES = frozenset({"placed", "failed", "skipped"})

_ID = re.compile(r"bsk_[0-9a-f]{24}")
_AGENT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")
_HASH = re.compile(r"[0-9a-f]{64}")
_CLIENT_REF = re.compile(r"[!-~]{1,128}")
_USER_REF = re.compile(r"usr_[A-Za-z0-9_-]{8,64}")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_CONSENT = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
_REASON = re.compile(r"[a-z][a-z0-9_]{0,39}")
_PURCHASE = re.compile(r"(?:ap|pp)_[0-9a-f]{24}")
_PRESENCE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{7,63}")
#: The proof kinds migration 327 admits (ADR-035 D7.1); services/agent_basket_presence.KINDS is the same list.
PRESENCE_KINDS = ("card_passkey", "wallet_sign_in")


async def ensure_schema() -> None:
    """Test fixture only. Production uses the separately approved migration."""
    from db.sql_migrations import split_statements

    source = Path(__file__).with_name("migrations") / "327_agent_product_baskets.sql.disabled"
    wanted = ("CREATE TABLE IF NOT EXISTS public.agent_product_baskets",
              "CREATE TABLE IF NOT EXISTS public.agent_product_basket_proofs",
              "CREATE TABLE IF NOT EXISTS public.agent_product_basket_stores",
              "CREATE INDEX IF NOT EXISTS agent_product_baskets_expires_at_idx",
              "CREATE UNIQUE INDEX IF NOT EXISTS agent_product_basket_proofs_one_approval_idx")
    for sql in split_statements(source.read_text(encoding="utf-8")):
        if any(w in sql for w in wanted):
            sql = (sql.replace("public.agent_product_basket_stores", STORES)
                   .replace("public.agent_product_basket_proofs", PROOFS)
                   .replace("public.agent_product_baskets", TABLE))
            # SQLite has no `::` cast; the text comparison it stands for is SQLite's own.
            await database.execute(sql if IS_POSTGRES else sql.replace("::text", ""))


def _time(value: Any) -> bool:
    return type(value) is int and 0 < value < 2**53


def _str(value: Any, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _minor(value: Any) -> bool:
    return type(value) is int and 0 < value < 2**53


def encode_data(data: Mapping[str, Any] | None) -> str | None:
    """Serialize a snapshot for storage, or raise ValueError if it is not plain, small and contact-free."""
    if data is None:
        return None
    if not isinstance(data, Mapping) or not _contact_free(data):
        raise ValueError("basket data must be a plain mapping with no buyer contact")
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if len(text.encode("utf-8")) > MAX_DATA_BYTES:
        raise ValueError("basket data too large")
    return text


def _basket(row: Any, stores: Sequence[Any]) -> dict | None:
    if row is None:
        return None
    out = dict(row)
    raw = out.get("data")
    out["data"] = json.loads(raw) if raw else None
    out["stores"] = sorted((dict(s) for s in stores), key=lambda s: s["store_no"])
    return out


_STORES_OF = f"SELECT * FROM {STORES} WHERE basket_id = :basket_id"


async def _with_stores(row: Any) -> dict | None:
    if row is None:
        return None
    return _basket(row, await database.fetch_all(_STORES_OF, {"basket_id": row["basket_id"]}))


_INSERT = f"""
    INSERT INTO {TABLE} (
        basket_id, agent_id, agent_user_ref_hash, client_reference, gateway_user_ref, phase, version, store_count,
        data, created_at, updated_at, expires_at
    ) VALUES (
        :basket_id, :agent_id, :agent_user_ref_hash, :client_reference, :gateway_user_ref, 'choosing', 1, :store_count,
        :data, :now, :now, :expires_at
    ) ON CONFLICT DO NOTHING RETURNING *
"""
_INSERT_STORE = f"""
    INSERT INTO {STORES} (basket_id, store_no, merchant_domain, state, version, idempotency_key, updated_at)
    VALUES (:basket_id, :store_no, :merchant_domain, 'pending', 1, :idempotency_key, :now)
"""
_BY_CLIENT_REF = f"""
    SELECT * FROM {TABLE}
     WHERE agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash AND client_reference = :client_reference
"""


async def open_or_get(
    *, agent_id: str, agent_user_ref_hash: str, client_reference: str, gateway_user_ref: str,
    merchant_domains: Sequence[str], now: int, expires_at: int, data: Mapping[str, Any] | None = None,
) -> tuple[str, dict] | None:
    """Create the basket with one store row per domain (in the order given), or return the one this
    (agent, buyer, client_reference) already has.

    Returns ("created", basket), ("existing", basket) when the same stores were asked for again, or ("conflict",
    basket) when the client_reference already names a different set of stores. None when an argument is malformed.
    A replay never refreshes, extends or reopens the existing basket.
    """
    domains = list(merchant_domains) if isinstance(merchant_domains, (list, tuple)) else []
    if not (_str(agent_id, _AGENT) and _str(agent_user_ref_hash, _HASH) and _str(client_reference, _CLIENT_REF)
            and _str(gateway_user_ref, _USER_REF) and 1 <= len(domains) <= MAX_STORES
            and all(_str(d, _HOST) for d in domains) and len({d.removeprefix("www.") for d in domains}) == len(domains)
            and _time(now) and _time(expires_at) and now < expires_at <= now + MAX_LIFETIME_SECONDS):
        return None
    try:
        encoded = encode_data(data)
    except ValueError:
        return None
    scope = dict(agent_id=agent_id, agent_user_ref_hash=agent_user_ref_hash, client_reference=client_reference)
    basket_id = "bsk_" + secrets.token_hex(12)
    async with database.transaction():
        row = await database.fetch_one(_INSERT, {
            **scope, "basket_id": basket_id, "gateway_user_ref": gateway_user_ref, "store_count": len(domains),
            "data": encoded, "now": now, "expires_at": expires_at,
        })
        if row is not None:
            for number, domain in enumerate(domains, start=1):
                await database.execute(_INSERT_STORE, {
                    "basket_id": basket_id, "store_no": number, "merchant_domain": domain,
                    "idempotency_key": "bpk_" + secrets.token_hex(18), "now": now,
                })
    if row is not None:
        return "created", await _with_stores(row)
    existing = await _with_stores(await database.fetch_one(_BY_CLIENT_REF, scope))
    if existing is None:
        # Lost to a concurrent insert on another unique key (a random id collision): not this caller's row.
        return None
    same = [s["merchant_domain"] for s in existing["stores"]] == domains
    return ("existing" if same else "conflict"), existing


_READ = f"SELECT * FROM {TABLE} WHERE basket_id = :basket_id AND agent_id = :agent_id"


async def read(*, basket_id: str, agent_id: str) -> dict | None:
    """Read one basket with its stores, scoped to the agent that created it. Another agent's id reads as missing."""
    if not (_str(basket_id, _ID) and _str(agent_id, _AGENT)):
        return None
    return await _with_stores(await database.fetch_one(_READ, {"basket_id": basket_id, "agent_id": agent_id}))


async def read_for_owner(*, agent_id: str, agent_user_ref_hash: str, client_reference: str) -> dict | None:
    if not (_str(agent_id, _AGENT) and _str(agent_user_ref_hash, _HASH) and _str(client_reference, _CLIENT_REF)):
        return None
    return await _with_stores(await database.fetch_one(_BY_CLIENT_REF, dict(
        agent_id=agent_id, agent_user_ref_hash=agent_user_ref_hash, client_reference=client_reference)))


def _in(names: Iterable[str], order: Sequence[str]) -> str:
    # Phase and state names come from the fixed tuples above, never from the caller's text.
    wanted = set(names)
    return ", ".join(f"'{n}'" for n in order if n in wanted)


async def advance(
    *, basket_id: str, agent_id: str, expected_version: int, to_phase: str, now: int,
    from_phases: Iterable[str] | None = None, **changes: Any,
) -> dict | None:
    """Compare-and-set one basket transition (not the approval: see approve()). Returns the basket, or None if it
    lost, was not allowed or was malformed.

    Allowed `changes`: data (mapping or None), only while choosing or ready. A basket past `expires_at` takes only
    `closed` before its approval; an approved basket may still place and finish.
    """
    if not (_str(basket_id, _ID) and _str(agent_id, _AGENT) and type(expected_version) is int
            and expected_version >= 1 and to_phase in _PHASES and _time(now) and set(changes) <= {"data"}):
        return None
    sources = {p for p, targets in _PHASES.items() if to_phase in targets}
    if to_phase == "approved":
        return None
    if from_phases is not None:
        wanted = set(from_phases)
        if not wanted <= set(PHASES):
            return None
        sources &= wanted
    if "data" in changes:
        sources &= {"choosing", "ready"}
    if not sources:
        return None
    sets = ["phase = :to_phase", "version = version + 1", "updated_at = :now"]
    params: dict[str, Any] = {"basket_id": basket_id, "agent_id": agent_id, "version": expected_version,
                              "to_phase": to_phase, "now": now}
    if "data" in changes:
        try:
            params["data"] = encode_data(changes["data"])
        except ValueError:
            return None
        sets.append("data = :data")
    live = "" if to_phase in ("closed", "placing", "finished") else " AND :now < expires_at"
    sql = (f"UPDATE {TABLE} SET {', '.join(sets)}"
           f" WHERE basket_id = :basket_id AND agent_id = :agent_id AND version = :version"
           f" AND phase IN ({_in(sources, PHASES)}){live} RETURNING *")
    return await _with_stores(await database.fetch_one(sql, params))


_APPROVE = f"""
    UPDATE {TABLE}
       SET phase = 'approved', version = version + 1, updated_at = :now, approved_at = :now,
           line_set_digest = :line_set_digest, display_hash = :display_hash, total_limit_minor = :total,
           consent_version = :consent_version, approval_expires_at = :approval_expires_at
     WHERE basket_id = :basket_id AND agent_id = :agent_id AND version = :version AND phase = 'ready'
       AND :now < expires_at
 RETURNING *
"""
_APPROVE_STORE = f"""
    UPDATE {STORES}
       SET state = 'approved', version = version + 1, updated_at = :now, limit_minor = :limit_minor,
           limit_approved_at = :now, limit_presence_ref = :presence_ref
     WHERE basket_id = :basket_id AND store_no = :store_no AND state = 'pending'
 RETURNING store_no
"""

# A proof is written once: its reference is the primary key, so a second approval or re-approval naming it writes
# nothing (ADR-035 D7.1, single use held by the database, not only by the verifier).
_PROOF = f"""
    INSERT INTO {PROOFS} (presence_ref, basket_id, store_no, kind, limit_minor, created_at)
    VALUES (:presence_ref, :basket_id, :store_no, :kind, :limit_minor, :now)
    ON CONFLICT DO NOTHING
 RETURNING presence_ref
"""


class _Lost(Exception):
    pass


def _presence(kind: Any, ref: Any) -> bool:
    return kind in PRESENCE_KINDS and _str(ref, _PRESENCE_REF)


async def proof(*, basket_id: str, presence_ref: Any) -> dict | None:
    """The proof a store's limit names, in its own basket, or None."""
    if not (_str(basket_id, _ID) and _str(presence_ref, _PRESENCE_REF)):
        return None
    row = await database.fetch_one(
        f"SELECT * FROM {PROOFS} WHERE basket_id = :basket_id AND presence_ref = :presence_ref",
        {"basket_id": basket_id, "presence_ref": presence_ref})
    return dict(row) if row is not None else None


async def approve(
    *, basket_id: str, agent_id: str, expected_version: int, now: int, line_set_digest: str, display_hash: str,
    consent_version: str, limits: Mapping[int, int], presence_kind: str, presence_ref: str,
) -> dict | None:
    """Write the buyer's one approval: ready -> approved, the proof of the buyer's presence (store_no 0, the total),
    and every listed store pending -> approved with its limit under that proof, in one transaction. Every store not
    listed must already be skipped, and at least one store must be listed. The caller has had the proof confirmed by
    the presence verifier (services/agent_basket_presence). Returns the basket, or None if anything lost, the proof
    was already used, or the input was malformed (and then nothing was written).
    """
    if not (_str(basket_id, _ID) and _str(agent_id, _AGENT) and type(expected_version) is int
            and expected_version >= 1 and _time(now) and _str(line_set_digest, _HASH) and _str(display_hash, _HASH)
            and _str(consent_version, _CONSENT) and isinstance(limits, Mapping) and 1 <= len(limits) <= MAX_STORES
            and all(type(n) is int and 1 <= n <= MAX_STORES and _minor(v) for n, v in limits.items())
            and _presence(presence_kind, presence_ref)):
        return None
    total = sum(limits.values())
    if not _minor(total):
        return None
    try:
        async with database.transaction():
            # The basket's CAS goes first: it takes the write lock, so a losing approval stops here.
            row = await database.fetch_one(_APPROVE, {
                "basket_id": basket_id, "agent_id": agent_id, "version": expected_version, "now": now,
                "line_set_digest": line_set_digest, "display_hash": display_hash, "total": total,
                "consent_version": consent_version, "approval_expires_at": now + APPROVAL_SECONDS,
            })
            if row is None:
                raise _Lost
            written = await database.fetch_one(_PROOF, {
                "presence_ref": presence_ref, "basket_id": basket_id, "store_no": 0, "kind": presence_kind,
                "limit_minor": total, "now": now})
            if written is None:
                raise _Lost
            current = await database.fetch_all(_STORES_OF, {"basket_id": basket_id})
            numbers = {s["store_no"] for s in current}
            if not set(limits) <= numbers or any(
                    s["state"] != "skipped" for s in current if s["store_no"] not in limits):
                raise _Lost
            for number, limit in sorted(limits.items()):
                done = await database.fetch_one(_APPROVE_STORE, {
                    "basket_id": basket_id, "store_no": number, "limit_minor": limit, "now": now,
                    "presence_ref": presence_ref})
                if done is None:
                    raise _Lost
    except _Lost:
        return None
    return await _with_stores(row)


async def advance_store(
    *, basket_id: str, agent_id: str, store_no: int, expected_version: int, to_state: str, now: int,
    purchase_id: str | None = None, reason: str | None = None, asked_minor: int | None = None,
) -> dict | None:
    """Compare-and-set one store transition. Returns the store row, or None if it lost, was not allowed or was
    malformed.

    - pending -> skipped while the basket is choosing or ready (the store left before the approval).
    - approved -> placing needs `purchase_id`, the basket approved or placing, and the store's limit approved less
      than APPROVAL_SECONDS ago.
    - placing -> placed | failed | paused; failed and paused need a `reason`; paused needs `asked_minor`, above the
      store's limit (what its checkout asked).
    - approved | paused -> skipped needs a `reason`.
    The basket is scoped by `agent_id`; another agent's basket reads as missing.
    """
    if not (_str(basket_id, _ID) and _str(agent_id, _AGENT) and type(store_no) is int and 1 <= store_no <= MAX_STORES
            and type(expected_version) is int and expected_version >= 1 and to_state in _STATES and _time(now)):
        return None
    sources = {s for s, targets in _STATES.items() if to_state in targets}
    if to_state == "approved":
        return None  # only approve() and reapprove_store() write a limit
    if (purchase_id is not None) != (to_state == "placing"):
        return None
    if to_state == "placing" and not _str(purchase_id, _PURCHASE):
        return None
    if to_state in ("failed", "paused", "skipped") and not _str(reason, _REASON):
        return None
    if to_state in ("placed", "placing") and reason is not None:
        return None
    if (asked_minor is not None) != (to_state == "paused") or (asked_minor is not None and not _minor(asked_minor)):
        return None
    if not sources:
        return None
    params: dict[str, Any] = {"basket_id": basket_id, "agent_id": agent_id, "store_no": store_no,
                              "version": expected_version, "to_state": to_state, "now": now}
    sets = ["state = :to_state", "version = version + 1", "updated_at = :now"]
    basket_ok = "b.phase NOT IN ('finished', 'closed')"
    extra = ""
    if to_state == "skipped":
        sets.append("reason = :reason")
        sets.append("asked_minor = NULL")
        params["reason"] = reason
        # Before the approval only a pending store leaves; after it, an approved or paused one.
        basket_ok = ("(s.state = 'pending' AND b.phase IN ('choosing', 'ready') AND :now < b.expires_at)"
                     " OR (s.state IN ('approved', 'paused') AND b.phase IN ('approved', 'placing'))")
    elif to_state == "placing":
        sets.append("purchase_id = :purchase_id")
        params["purchase_id"] = purchase_id
        params["window"] = APPROVAL_SECONDS
        basket_ok = "b.phase IN ('approved', 'placing')"
        extra = " AND :now < limit_approved_at + :window"
    elif to_state == "failed":
        sets.append("reason = :reason")
        params["reason"] = reason
    elif to_state == "paused":
        sets += ["reason = :reason", "asked_minor = :asked_minor"]
        params.update(reason=reason, asked_minor=asked_minor)
        extra = " AND :asked_minor > limit_minor"
    sql = (f"UPDATE {STORES} SET {', '.join(sets)}"
           f" WHERE basket_id = :basket_id AND store_no = :store_no AND version = :version"
           f" AND state IN ({_in(sources, STATES)}){extra}"
           f" AND EXISTS (SELECT 1 FROM {TABLE} b, {STORES} s WHERE b.basket_id = :basket_id"
           f" AND b.agent_id = :agent_id AND s.basket_id = b.basket_id AND s.store_no = :store_no AND ({basket_ok}))"
           f" RETURNING *")
    row = await database.fetch_one(sql, params)
    return dict(row) if row is not None else None


_REAPPROVE = f"""
    UPDATE {STORES}
       SET state = 'approved', version = version + 1, updated_at = :now, limit_minor = :limit_minor,
           limit_approved_at = :now, reason = NULL, asked_minor = NULL, limit_presence_ref = :presence_ref
     WHERE basket_id = :basket_id AND store_no = :store_no AND version = :version AND state = 'paused'
       AND :limit_minor > limit_minor AND :limit_minor >= asked_minor
       AND EXISTS (SELECT 1 FROM {TABLE} b WHERE b.basket_id = :basket_id AND b.agent_id = :agent_id
                   AND b.phase IN ('approved', 'placing'))
 RETURNING *
"""


async def reapprove_store(
    *, basket_id: str, agent_id: str, store_no: int, expected_version: int, now: int, limit_minor: int,
    presence_kind: str, presence_ref: str,
) -> dict | None:
    """The buyer's own approval of a paused store's new, higher limit (at least what it asked): paused -> approved
    under its own new proof of presence (store_no, the new limit), and its window restarts. A proof already used
    (by the basket's approval or any re-approval) writes nothing.

    The basket's approval record is not rewritten; the store row carries its own new limit and time. The purchase
    the store tried is kept on the row until its next placing names a new one. Returns the store row, or None.
    """
    if not (_str(basket_id, _ID) and _str(agent_id, _AGENT) and type(store_no) is int and 1 <= store_no <= MAX_STORES
            and type(expected_version) is int and expected_version >= 1 and _time(now) and _minor(limit_minor)
            and _presence(presence_kind, presence_ref)):
        return None
    try:
        async with database.transaction():
            written = await database.fetch_one(_PROOF, {
                "presence_ref": presence_ref, "basket_id": basket_id, "store_no": store_no, "kind": presence_kind,
                "limit_minor": limit_minor, "now": now})
            if written is None:
                raise _Lost
            row = await database.fetch_one(_REAPPROVE, {
                "basket_id": basket_id, "agent_id": agent_id, "store_no": store_no, "version": expected_version,
                "now": now, "limit_minor": limit_minor, "presence_ref": presence_ref})
            if row is None:
                raise _Lost  # rolls the proof back: a refused re-approval leaves no row
    except _Lost:
        return None
    return dict(row)


_DUE = f"""
    SELECT basket_id, agent_id FROM {TABLE}
     WHERE phase IN ('approved', 'placing')
     ORDER BY updated_at, basket_id
     LIMIT :limit
"""


async def due_for_placing(*, limit: int = 50) -> list[dict]:
    """Baskets the placing driver still has work on (approved or placing), the least recently touched first."""
    if type(limit) is not int or not 1 <= limit <= 500:
        return []
    return [dict(row) for row in await database.fetch_all(_DUE, {"limit": limit})]


_CLEAR_DATA = f"""
    UPDATE {TABLE} SET data = NULL
     WHERE data IS NOT NULL AND expires_at <= :cutoff AND phase NOT IN ('approved', 'placing')
"""
_UNUSED = f"""
    SELECT basket_id FROM {TABLE} WHERE approved_at IS NULL AND expires_at <= :cutoff
"""
_DELETE_STORES = f"DELETE FROM {STORES} WHERE basket_id IN ({_UNUSED})"
_DELETE_UNUSED = f"DELETE FROM {TABLE} WHERE approved_at IS NULL AND expires_at <= :cutoff"


async def purge(*, now: int) -> dict[str, int]:
    """Clear snapshots, and delete baskets the buyer never approved, RETENTION_SECONDS after expiry.

    An approved basket keeps its non-contact columns and its stores (the link from the agent's client_reference to
    each store's purchase). A basket still approved or placing keeps its snapshot until it finishes.
    """
    if not _time(now):
        raise ValueError("now must be whole Unix seconds")
    cutoff = now - RETENTION_SECONDS
    async with database.transaction():
        await database.execute(_DELETE_STORES, {"cutoff": cutoff})
        deleted = await database.fetch_all(_DELETE_UNUSED + " RETURNING basket_id", {"cutoff": cutoff})
        cleared = await database.fetch_all(_CLEAR_DATA + " RETURNING basket_id", {"cutoff": cutoff})
    return {"deleted": len(deleted), "cleared": len(cleared)}
