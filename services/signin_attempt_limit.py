"""How often a password may be guessed: counted in the database, per account and address, account, address, and in all.

THE ORDER IS THE POINT. An attempt is taken and COMMITTED before the account is looked at or anything is compared. A
right password removes its attempt: only failures use up a limit, and successes leave nothing behind. Whatever cannot
be counted (a database error, a lock not had in 1 s) is not compared.

NOTHING HERE KNOWS WHETHER AN ACCOUNT EXISTS. The account is counted as what was TYPED, after the same normalisation
as the lookup. The lookup runs for every attempt, and a bcrypt does too, against the stored hash or a dummy one
(utils/password_check.py). The same work, the same answer.

WHERE. One row per attempt in shop_login_otps with a channel of its own ("password", "pwset"): no migration. Every
statement that reads that table names its channel (tests/test_shop_login_otps_channel_pin.py), so these rows are
never a code and never count as one. They hold no personal data: the account and the address are keyed tags, and
otp_code is random and has the shape of a stored tag, which the purge of old codes deletes. The address sum has no
index; the limit over everyone keeps an hour small.

JWT SECRET ROTATION. The tags' key is derived from it, so a rotation starts every count again; while two revisions with
different secrets serve, each counts its own.

Failures are counted per account AND address, so one address's failures refuse the account for that address only. A
refused attempt counts nothing, so a limit is free again an hour after the last attempt that counted. `clear_account`
forgets an account's failures when its owner proved the mailbox: a password reset was COMPLETED, or an email code
signed in. A cleared row stops counting for the account and goes on counting for its address and in all.

Read from their code on 2026-12-01: the employee, agent and merchant portals call this API from the browser; the two
shopper apps proxy it through their own server, so their users share an address.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable, Optional, Tuple

from config.settings import require_jwt_secret
from db.database import IS_POSTGRES, database
from utils.logger import logger as operator_logger
from utils.password_check import Busy, bcrypt_check, password_slot

__all__ = [
    "PASSWORD", "PASSWORD_SET", "STAFF", "Attempt", "Busy", "Kind", "TooManyAttempts", "check_password", "clear_account", "guard",
    "proven", "take_attempt",
]

WINDOW_SECONDS = 3600


@dataclass(frozen=True)
class Kind:
    """What is guessed. `channel` is the row's channel (VARCHAR(10)); None is no limit of that sort.

    Failures per pair, account and address are counted over `channel` and `with_channel` together; the total over
    `channel` alone.
    """

    channel: str
    with_channel: str
    per_pair: int
    per_account: int
    per_address: Optional[int] = None
    total: Optional[int] = None
    #: Written as they are when a failure uses up the account for its address, or for all of them. No email and no
    #: address in them: an alert keys on the text.
    pair_line: Optional[str] = None
    account_line: Optional[str] = None


#: ONE counter for every sign-in route: shopper, merchant, agent, employee and admin. An attempt on one counts on all
#: for its account and address. The shopper route and the portal routes have a total each.
PASSWORD = Kind("password", "portal", per_pair=10, per_account=40, per_address=300, total=2000)
#: The portal sign-in routes refuse earlier, whatever was typed.
STAFF = Kind("portal", "password", per_pair=5, per_account=40, per_address=300, total=2000,
             pair_line="auth_login_pair_limit_reached", account_line="auth_login_account_limit_reached")
#: The CURRENT password, asked of someone already signed in. A session is needed, so only the account is limited.
PASSWORD_SET = Kind("pwset", "pwset", per_pair=10, per_account=10)


class TooManyAttempts(Exception):
    def __init__(self, limit: str) -> None:
        super().__init__(limit)
        self.limit = limit  # "pair" | "account" | "address" | "total"


# ── tags ─────────────────────────────────────────────────────────────────────────────────────────────────────

_KEY_LABEL = b"pivota accounts: sign-in attempt tag key: v1"


def tag(kind: Kind, what: str, value: str) -> str:
    """`value` as the row holds it: 132 bits of a keyed hash. Different per counter and per use."""
    counter = min(kind.channel, kind.with_channel)  # the two sign-in channels are one counter
    key = hmac.new(require_jwt_secret().encode("utf-8"), _KEY_LABEL, hashlib.sha256).digest()
    message = f"{counter}\x00{what}\x00{value}".encode("utf-8", "surrogatepass")
    digest = hmac.new(key, message, hashlib.sha256).digest()
    return "pw:" + base64.urlsafe_b64encode(digest).decode("ascii")[:22]


# ── the counter ──────────────────────────────────────────────────────────────────────────────────────────────

_ISOLATION_SQL = "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"  # the sums are read after the locks, in new statements
_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '1s'"
_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(CAST(:key AS text), 0))"

_FAILED_SQL = """
    SELECT COALESCE(SUM(CASE WHEN channel = :channel THEN 1 ELSE 0 END), 0) AS total,
           COALESCE(SUM(CASE WHEN email_normalized = :account AND consumed_at IS NULL THEN 1 ELSE 0 END), 0) AS account,
           COALESCE(SUM(CASE WHEN email_normalized = :account AND consumed_at IS NULL AND ip_address = :address
                             THEN 1 ELSE 0 END), 0) AS pair,
           COALESCE(SUM(CASE WHEN ip_address = :address THEN 1 ELSE 0 END), 0) AS address
      FROM shop_login_otps
     WHERE channel IN (:channel, :with_channel)
       AND created_at > clock_timestamp() - INTERVAL '3600 seconds'
"""
_FAILED_SQL_SQLITE = """
    SELECT COALESCE(SUM(CASE WHEN channel = :channel THEN 1 ELSE 0 END), 0) AS total,
           COALESCE(SUM(CASE WHEN email_normalized = :account AND consumed_at IS NULL THEN 1 ELSE 0 END), 0) AS account,
           COALESCE(SUM(CASE WHEN email_normalized = :account AND consumed_at IS NULL AND ip_address = :address
                             THEN 1 ELSE 0 END), 0) AS pair,
           COALESCE(SUM(CASE WHEN ip_address = :address THEN 1 ELSE 0 END), 0) AS address
      FROM shop_login_otps
     WHERE channel IN (:channel, :with_channel)
       AND created_at > datetime('now', '-3600 seconds')
"""
# The row is stored by ONE statement that counts and inserts; it inserts nothing once a limit is reached.
_TAKE_SQL = """
    INSERT INTO shop_login_otps
           (channel, email_normalized, otp_code, ip_address, created_at, expires_at, attempt_count, max_attempts)
    SELECT CAST(:channel AS varchar), CAST(:account AS varchar), CAST(:code AS varchar), CAST(:address AS varchar),
           clock_timestamp(), clock_timestamp() + INTERVAL '600 seconds', 1, 1
      FROM (SELECT COALESCE(SUM(CASE WHEN channel = CAST(:channel AS varchar) THEN 1 ELSE 0 END), 0) AS total,
                   COALESCE(SUM(CASE WHEN email_normalized = CAST(:account AS varchar) AND consumed_at IS NULL THEN 1 ELSE 0 END), 0) AS account,
                   COALESCE(SUM(CASE WHEN email_normalized = CAST(:account AS varchar) AND consumed_at IS NULL AND ip_address = CAST(:address AS varchar)
                                     THEN 1 ELSE 0 END), 0) AS pair,
                   COALESCE(SUM(CASE WHEN ip_address = CAST(:address AS varchar) THEN 1 ELSE 0 END), 0) AS address
              FROM shop_login_otps
             WHERE channel IN (CAST(:channel AS varchar), CAST(:with_channel AS varchar))
               AND created_at > clock_timestamp() - INTERVAL '3600 seconds') AS failed
     WHERE failed.pair < CAST(:per_pair AS bigint) AND failed.account < CAST(:per_account AS bigint)
       AND failed.address < CAST(:per_address AS bigint)
       AND failed.total < CAST(:most AS bigint)
    RETURNING id
"""
_TAKE_SQL_SQLITE = """
    INSERT INTO shop_login_otps
           (channel, email_normalized, otp_code, ip_address, created_at, expires_at, attempt_count, max_attempts)
    SELECT :channel, :account, :code, :address, datetime('now'), datetime('now', '+600 seconds'), 1, 1
      FROM (SELECT COALESCE(SUM(CASE WHEN channel = :channel THEN 1 ELSE 0 END), 0) AS total,
                   COALESCE(SUM(CASE WHEN email_normalized = :account AND consumed_at IS NULL THEN 1 ELSE 0 END), 0) AS account,
                   COALESCE(SUM(CASE WHEN email_normalized = :account AND consumed_at IS NULL AND ip_address = :address
                                     THEN 1 ELSE 0 END), 0) AS pair,
                   COALESCE(SUM(CASE WHEN ip_address = :address THEN 1 ELSE 0 END), 0) AS address
              FROM shop_login_otps
             WHERE channel IN (:channel, :with_channel)
               AND created_at > datetime('now', '-3600 seconds')) AS failed
     WHERE failed.pair < :per_pair AND failed.account < :per_account AND failed.address < :per_address AND failed.total < :most
    RETURNING id
"""
_SUCCEEDED_SQL = "DELETE FROM shop_login_otps WHERE id = :id AND channel = :channel RETURNING id"
# Not a delete: a cleared row goes on counting for its address and in all.
_CLEAR_SQL = """
    UPDATE shop_login_otps SET consumed_at = CURRENT_TIMESTAMP
     WHERE channel IN (:channel, :with_channel) AND email_normalized = :account AND consumed_at IS NULL
    RETURNING id
"""
_NO_LIMIT = 2**31


async def _reached(kind: Kind, account: str, address: str) -> Optional[str]:
    failed = await database.fetch_one(
        _FAILED_SQL if IS_POSTGRES else _FAILED_SQL_SQLITE,
        {"channel": kind.channel, "with_channel": kind.with_channel, "account": account, "address": address})
    if failed["account"] >= kind.per_account:
        return "account"
    if failed["pair"] >= kind.per_pair:
        return "pair"
    if kind.per_address is not None and failed["address"] >= kind.per_address:
        return "address"
    if kind.total is not None and failed["total"] >= kind.total:
        return "total"
    return None


async def _lock(kind: Kind, what: str) -> None:
    """The account's and the address's lock are the counter's; the total's is the channel's."""
    if IS_POSTGRES:
        scope = kind.channel if what == "all" else min(kind.channel, kind.with_channel)
        await database.execute(_LOCK_SQL, {"key": f"signin:{scope}:{what}"})


async def take_attempt(kind: Kind, *, account: str, address: str) -> int:
    """Count one attempt and commit it; its row id. Raises TooManyAttempts, or whatever the database raised."""
    account, address = tag(kind, "account", account), tag(kind, "address", address)
    # Cheap first look, no lock: an attempt over a limit is refused without waiting.
    limit = await _reached(kind, account, address)
    if limit:
        raise TooManyAttempts(limit)
    async with database.transaction():
        if IS_POSTGRES:
            await database.execute(_ISOLATION_SQL)
            await database.execute(_LOCK_TIMEOUT_SQL)
        # One order for everyone (account, address, all), so no two wait for each other.
        await _lock(kind, f"account:{account}")
        if kind.per_address is not None:
            await _lock(kind, f"address:{address}")
        if kind.total is not None:
            await _lock(kind, "all")
        taken = await database.fetch_all(_TAKE_SQL if IS_POSTGRES else _TAKE_SQL_SQLITE, {
            "channel": kind.channel, "with_channel": kind.with_channel, "account": account, "address": address,
            "code": "h" + secrets.token_urlsafe(12)[:11],
            "per_pair": kind.per_pair, "per_account": kind.per_account,
            "per_address": _NO_LIMIT if kind.per_address is None else kind.per_address,
            "most": _NO_LIMIT if kind.total is None else kind.total})
        if taken:
            return int(taken[0]["id"])
        limit = await _reached(kind, account, address)
    raise TooManyAttempts(limit or "account")


async def attempt_succeeded(kind: Kind, attempt_id: int) -> None:
    """Stop counting this attempt. A failure here only leaves one attempt counted."""
    await database.fetch_all(_SUCCEEDED_SQL, {"id": attempt_id, "channel": kind.channel})


async def clear_account(account: str) -> None:
    """The owner proved the mailbox: forget the failures on this account. Never raises: it must not undo that proof."""
    for kind in (PASSWORD, PASSWORD_SET):
        try:
            await database.fetch_all(
                _CLEAR_SQL, {"channel": kind.channel, "with_channel": kind.with_channel,
                             "account": tag(kind, "account", account)})
        except Exception as exc:  # noqa: BLE001
            operator_logger.warning("signin attempts not cleared: error_type=%s", type(exc).__name__)


# ── the guard ────────────────────────────────────────────────────────────────────────────────────────────────


class Attempt:
    """One counted attempt. `right` is set where a password is proven, and only there; otherwise it stays counted."""

    right = False


def proven(attempt: Optional[Attempt]) -> None:
    """Called by a sign-in on the line where its comparison succeeded (with no attempt when it is called directly)."""
    if attempt is not None:
        attempt.right = True


@asynccontextmanager
async def guard(kind: Kind, *, account: str, address: str) -> AsyncIterator[Attempt]:
    """A slot, then a counted and committed attempt, then the body. Whatever the body compares, it compares inside.

    Raises TooManyAttempts, Busy or a database error before the body runs.
    """
    async with password_slot(address):
        attempt_id = await take_attempt(kind, account=account, address=address)
        attempt = Attempt()
        try:
            yield attempt
        finally:
            if attempt.right:
                try:
                    await attempt_succeeded(kind, attempt_id)
                except Exception:  # noqa: BLE001 - it only leaves one attempt counted; the password was right
                    pass
            elif kind.pair_line or kind.account_line:
                await _say_when_locked(kind, account, address)


async def _say_when_locked(kind: Kind, account: str, address: str) -> None:
    """One line when this failure used up the account, for whatever was typed: it says nothing about who exists."""
    try:
        tags = tag(kind, "account", account), tag(kind, "address", address)
        line = {"account": kind.account_line, "pair": kind.pair_line}.get(await _reached(kind, *tags) or "")
        if line:
            operator_logger.warning(line)
    except Exception:  # noqa: BLE001 - a log line must not change the answer
        pass


async def check_password(
    kind: Kind, *, account: str, address: str, password: str,
    lookup: Callable[[], Awaitable[Tuple[Optional[str], Any]]],
) -> Any:
    """What `lookup` found beside the hash when the password is right, else None: one guarded comparison.

    `lookup` returns (stored hash or None, anything). It runs once for every attempt, after it is counted.
    """
    async with guard(kind, account=account, address=address) as attempt:
        stored, found = await lookup()
        attempt.right = await bcrypt_check(password, stored)
        return found if attempt.right else None
