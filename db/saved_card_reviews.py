"""Record one buyer review per saved-card purchase (migration 321).

Only the verified caller may derive owner/session hashes and fresh facts.
The caller supplies server time in whole Unix seconds after locking the rail.
The ledger records a decision, never an execution grant or rail transition.
Each write has one winner. A caller retrying after a lost response must read
under the original owner and session scope before returning an earlier result.
"""

from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Literal

from db.database import database

_ACTIONS = {"confirm": "confirmed", "cancel": "cancelled", "invalidate": "invalidated", "expire": "expired"}
_HASH = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"[!-~]{1,32}")


async def ensure_schema() -> None:
    """Test fixture only. Production uses the separately approved migration."""
    from db.sql_migrations import split_statements

    source = Path(__file__).with_name("migrations") / "321_saved_card_reviews.sql.disabled"
    ddl, = (sql for sql in split_statements(source.read_text(encoding="utf-8"))
            if "CREATE TABLE IF NOT EXISTS public.saved_card_reviews" in sql)
    await database.execute(ddl.replace("public.saved_card_reviews", "saved_card_reviews"))


def _valid_time(value: int) -> bool:
    return type(value) is int and 0 < value < 2**63


def _scope(purchase_id: str, agent_id: str, owner_hash: str, session_hash: str) -> dict | None:
    if not (all(type(v) is str for v in (purchase_id, agent_id, owner_hash, session_hash))
            and re.fullmatch(r"pp_[0-9a-f]{24}", purchase_id)
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}", agent_id)
            and _HASH.fullmatch(owner_hash) and _HASH.fullmatch(session_hash)):
        return None
    return dict(purchase_id=purchase_id, agent_id=agent_id, owner_hash=owner_hash, session_hash=session_hash)


_ISSUE = """
    INSERT INTO saved_card_reviews (
        review_id, purchase_id, rail_purchase_id, agent_id, owner_hash, session_hash,
        card_handle, facts_digest, offer_digest, currency, total_minor, terms_version, privacy_version, issued_at, expires_at, status
    ) VALUES (
        :review_id, :purchase_id, :rail_purchase_id, :agent_id, :owner_hash, :session_hash,
        :card_handle, :facts_digest, :offer_digest, :currency, :total_minor, :terms_version, :privacy_version, :now, :expires_at, 'pending'
    ) ON CONFLICT DO NOTHING RETURNING *
"""


async def issue(
    *, purchase_id: str, rail_purchase_id: str, agent_id: str, owner_hash: str, session_hash: str,
    card_handle: str, facts_digest: str, offer_digest: str, currency: str, total_minor: int,
    terms_version: str, privacy_version: str, expires_at: int, now: int,
) -> dict | None:
    scope = _scope(purchase_id, agent_id, owner_hash, session_hash)
    if not (scope and _valid_time(now) and _valid_time(expires_at) and expires_at > now
            and all(type(v) is str for v in (rail_purchase_id, card_handle, facts_digest,
                                             offer_digest, currency, terms_version, privacy_version))
            and re.fullmatch(r"ap_[0-9a-f]{24}", rail_purchase_id)
            and re.fullmatch(r"[0-9a-f]{24}", card_handle)
            and _HASH.fullmatch(facts_digest) and _HASH.fullmatch(offer_digest)
            and currency == "USD" and type(total_minor) is int and 0 < total_minor < 2**53
            and _VERSION.fullmatch(terms_version) and _VERSION.fullmatch(privacy_version)):
        return None
    row = await database.fetch_one(_ISSUE, {
        **scope, "review_id": "scr_" + secrets.token_hex(16), "rail_purchase_id": rail_purchase_id,
        "offer_digest": offer_digest, "currency": currency, "total_minor": total_minor,
        "card_handle": card_handle, "facts_digest": facts_digest, "terms_version": terms_version,
        "privacy_version": privacy_version, "now": now, "expires_at": expires_at,
    })
    return dict(row) if row is not None else None


_LOOKUP = """
    SELECT * FROM saved_card_reviews
     WHERE purchase_id = :purchase_id AND agent_id = :agent_id
       AND owner_hash = :owner_hash AND session_hash = :session_hash
"""


async def lookup(*, purchase_id: str, agent_id: str, owner_hash: str, session_hash: str) -> dict | None:
    scope = _scope(purchase_id, agent_id, owner_hash, session_hash)
    if not scope:
        return None
    row = await database.fetch_one(_LOOKUP, scope)
    return dict(row) if row is not None else None


_DECIDE = """
    UPDATE saved_card_reviews SET status = :status, decided_at = :now
     WHERE purchase_id = :purchase_id AND agent_id = :agent_id
       AND owner_hash = :owner_hash AND session_hash = :session_hash
       AND review_id = :review_id AND facts_digest = :expected_digest
       AND status = 'pending' AND issued_at <= :now
       AND (:status <> 'confirmed' OR :now < expires_at)
       AND (:status <> 'expired' OR :now >= expires_at)
    RETURNING *
"""


async def decide(
    *, purchase_id: str, agent_id: str, owner_hash: str, session_hash: str,
    review_id: str, expected_digest: str, action: Literal["confirm", "cancel", "invalidate", "expire"], now: int,
) -> dict | None:
    scope = _scope(purchase_id, agent_id, owner_hash, session_hash)
    if not (scope and _valid_time(now) and type(action) is str and action in _ACTIONS
            and type(review_id) is str and re.fullmatch(r"scr_[0-9a-f]{32}", review_id)
            and type(expected_digest) is str and _HASH.fullmatch(expected_digest)):
        return None
    row = await database.fetch_one(_DECIDE, {
        **scope, "review_id": review_id, "expected_digest": expected_digest, "status": _ACTIONS[action], "now": now,
    })
    return dict(row) if row is not None else None
