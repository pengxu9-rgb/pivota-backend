"""The VIC broker's private journal (migration 324). Service-internal: nothing here is shown to an agent.

One row per ledger operation (vic_operations). It pins the provider objects the operation may touch, set once
at claim, and the provider token it was answered with, set once afterwards. No credential is ever stored. The
passkey link is stored only as AES-GCM ciphertext bound to its operation, and dropped once it expires or the
grant is verified.
"""
from __future__ import annotations

import os
import re
import secrets
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from db.database import database

KEY_ENV = "AGENPAS_VIC_JOURNAL_KEY"
CHALLENGE_SECONDS = 900  # measured: payment_url_expires_in on the testing host
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_TOKEN = re.compile(r"ptk_[A-Za-z0-9_-]{1,60}")
_STATUSES = ("PENDING", "ACTIVE", "REVOKED")


class JournalError(Exception):
    """Refused. Never carries an identifier, link or SQL."""


def _now() -> int:
    return int(time.time())


def alias() -> str:
    return "vault_" + secrets.token_hex(16)


def _key() -> bytes:
    raw = os.getenv(KEY_ENV, "")
    if not re.fullmatch(r"[0-9a-f]{64}", raw):
        raise JournalError
    return bytes.fromhex(raw)


def seal(operation_id: str, link: str) -> bytes:
    nonce = secrets.token_bytes(12)
    return nonce + AESGCM(_key()).encrypt(nonce, link.encode("utf-8"), b"pivota.vic-challenge.v1\0" +
                                          operation_id.encode("ascii"))


def unseal(operation_id: str, sealed: bytes) -> str:
    try:
        return AESGCM(_key()).decrypt(sealed[:12], sealed[12:], b"pivota.vic-challenge.v1\0" +
                                      operation_id.encode("ascii")).decode("utf-8")
    except JournalError:
        raise
    except Exception:
        raise JournalError from None


_OPERATION = """
    SELECT o.operation_id, o.authorization_id, o.kind, o.status, o.purchase_id, o.review_id, o.rail_purchase_id,
           a.agent_id, a.owner_hash, a.state AS grant_state, a.authorization_ref
      FROM vic_operations o JOIN vic_authorizations a ON a.authorization_id = o.authorization_id
     WHERE o.operation_id = :operation_id
"""
_INSERT = """
    INSERT INTO vic_provider_journal (operation_id, authorization_id, kind, member_id, method_id, provider_id,
        root_token_id, reference, state, created_at, updated_at)
    VALUES (:operation_id, :authorization_id, :kind, :member_id, :method_id, :provider_id, :root_token_id,
            :reference, 'claimed', :now, :now)
    ON CONFLICT DO NOTHING RETURNING operation_id
"""
_ROW = "SELECT * FROM vic_provider_journal WHERE operation_id = :operation_id"
_GRANT = """
    SELECT * FROM vic_provider_journal
     WHERE authorization_id = :authorization_id AND kind = 'create' AND state = 'verified'
       AND token_id IS NOT NULL AND passkey_seen_at IS NOT NULL
"""
_TOKEN_SET = """
    UPDATE vic_provider_journal
       SET token_id = :token_id, observed = CAST(:observed AS VARCHAR(8)),
           state = CASE WHEN state = 'verified' THEN 'verified' ELSE 'journaled' END,
           grant_alias = CASE WHEN kind = 'create' THEN COALESCE(grant_alias, :grant_alias) END,
           credential_alias = CASE WHEN kind <> 'revoke' THEN COALESCE(credential_alias, :credential_alias) END,
           pending_seen_at = CASE WHEN kind = 'create' AND CAST(:observed AS VARCHAR(8)) = 'PENDING'
                                  THEN COALESCE(pending_seen_at, :now) ELSE pending_seen_at END,
           updated_at = :now
     WHERE operation_id = :operation_id AND state IN ('claimed','journaled','verified')
       AND (token_id IS NULL OR token_id = :token_id)
     RETURNING operation_id
"""
_CHALLENGE = """
    UPDATE vic_provider_journal SET challenge_alias = COALESCE(challenge_alias, :alias), challenge_cipher = :cipher,
           challenge_expires_at = :expires, updated_at = :now
     WHERE operation_id = :operation_id AND kind = 'create' AND token_id = :token_id AND observed = 'PENDING'
       AND passkey_seen_at IS NULL RETURNING challenge_alias
"""
_VERIFIED = """
    UPDATE vic_provider_journal
       SET state = 'verified', observed = CAST(:observed AS VARCHAR(8)),
           passkey_seen_at = CASE WHEN kind = 'create' AND CAST(:observed AS VARCHAR(8)) = 'ACTIVE'
                                  THEN COALESCE(passkey_seen_at, :now) ELSE passkey_seen_at END,
           challenge_cipher = CASE WHEN CAST(:observed AS VARCHAR(8)) = 'PENDING' THEN challenge_cipher END,
           challenge_expires_at = CASE WHEN CAST(:observed AS VARCHAR(8)) = 'PENDING' THEN challenge_expires_at END,
           updated_at = :now
     WHERE operation_id = :operation_id AND token_id = :token_id AND state IN ('journaled','verified')
       AND (CAST(:observed AS VARCHAR(8)) <> 'ACTIVE' OR kind <> 'create' OR pending_seen_at IS NOT NULL)
     RETURNING *
"""
_UNRESOLVED = """
    UPDATE vic_provider_journal SET state = 'unresolved', challenge_cipher = NULL, challenge_expires_at = NULL,
           updated_at = :now
     WHERE operation_id = :operation_id AND state <> 'verified'
"""
_PURGE = """
    UPDATE vic_provider_journal SET challenge_cipher = NULL, challenge_expires_at = NULL, updated_at = :now
     WHERE challenge_cipher IS NOT NULL AND challenge_expires_at <= :now RETURNING operation_id
"""


def _check_id(value: object, pattern: re.Pattern = _ID) -> str:
    if type(value) is not str or not pattern.fullmatch(value):
        raise JournalError
    return value


async def operation(operation_id: str) -> dict | None:
    """The ledger operation with its grant's owner, for the broker's own checks."""
    row = await database.fetch_one(_OPERATION, dict(operation_id=_check_id(operation_id)))
    return dict(row) if row else None


async def claim(*, operation_id: str, authorization_id: str, kind: str, member_id: str, method_id: str,
                provider_id: str | None, root_token_id: str | None, reference: str | None) -> bool:
    """Insert the operation's scope once. False = already claimed: an uncertain attempt is never re-claimed."""
    for value in (operation_id, authorization_id, member_id, method_id):
        _check_id(value)
    if provider_id != "@default":  # the default-store marker (evonet_vic_wire.SANDBOX_DEFAULT_STORE)
        _check_id(provider_id)
    if reference is not None:
        _check_id(reference)
    if root_token_id is not None:
        _check_id(root_token_id, _TOKEN)
    if kind not in ("create", "draw", "revoke") or (kind == "create") != (root_token_id is None) \
            or (kind == "revoke") != (reference is None):
        raise JournalError
    row = await database.fetch_one(_INSERT, dict(
        operation_id=operation_id, authorization_id=authorization_id, kind=kind, member_id=member_id,
        method_id=method_id, provider_id=provider_id, root_token_id=root_token_id, reference=reference,
        now=_now()))
    return row is not None


async def row(operation_id: str) -> dict | None:
    found = await database.fetch_one(_ROW, dict(operation_id=_check_id(operation_id)))
    return dict(found) if found else None


async def grant(authorization_id: str) -> dict | None:
    """The grant's create, only once our own read saw its passkey completed."""
    found = await database.fetch_one(_GRANT, dict(authorization_id=_check_id(authorization_id)))
    return dict(found) if found else None


async def set_token(operation_id: str, token_id: str, observed: str) -> bool:
    """Pin the provider token once. A different token later is refused (and the caller marks it unresolved)."""
    _check_id(token_id, _TOKEN)
    if observed not in _STATUSES:
        raise JournalError
    found = await database.fetch_one(_TOKEN_SET, dict(
        operation_id=_check_id(operation_id), token_id=token_id, observed=observed, grant_alias=alias(),
        credential_alias=alias(), now=_now()))
    return found is not None


async def set_challenge(operation_id: str, token_id: str, link: str) -> str | None:
    now = _now()
    found = await database.fetch_one(_CHALLENGE, dict(
        operation_id=_check_id(operation_id), token_id=_check_id(token_id, _TOKEN), alias=alias(),
        cipher=seal(operation_id, link), expires=now + CHALLENGE_SECONDS, now=now))
    return found["challenge_alias"] if found else None


async def verified(operation_id: str, token_id: str, observed: str) -> dict | None:
    """Record what an independent read saw. A create turns ACTIVE only after we journaled it PENDING."""
    if observed not in _STATUSES:
        raise JournalError
    found = await database.fetch_one(_VERIFIED, dict(
        operation_id=_check_id(operation_id), token_id=_check_id(token_id, _TOKEN), observed=observed,
        now=_now()))
    return dict(found) if found else None


async def unresolved(operation_id: str) -> None:
    await database.execute(_UNRESOLVED, dict(operation_id=_check_id(operation_id), now=_now()))


async def challenge_link(operation_id: str, challenge_alias: str) -> str | None:
    """The live passkey link for the buyer page, or None once it has expired or the grant was verified."""
    found = await row(operation_id)
    if (not found or found["challenge_alias"] != challenge_alias or found["challenge_cipher"] is None
            or _now() >= found["challenge_expires_at"]):
        return None
    return unseal(operation_id, bytes(found["challenge_cipher"]))


async def purge_expired_challenges() -> int:
    # Counted by RETURNING: `execute` answers the last row id, not a row count (0 on PostgreSQL).
    return len(await database.fetch_all(_PURGE, dict(now=_now())))


async def count_unresolved() -> int:
    """Rows the broker could not tie to one provider token: each needs an operator."""
    return int(await database.fetch_val("SELECT count(*) FROM vic_provider_journal WHERE state = 'unresolved'")
               or 0)

