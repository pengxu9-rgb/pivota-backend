"""
Accounts & Orders - customer-facing account tables.

These tables are intentionally separate from the legacy `users` table that
powers employee / merchant / agent logins, to avoid coupling and migration
complexity. They are used by the Accounts & Orders API (auth + orders).
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import (
    Table,
    Column,
    Integer,
    String,
    Boolean,
    DateTime,
    Float,
    Text,
    JSON,
    UniqueConstraint,
)
from sqlalchemy.sql import func

from db.auth_identity import upsert_membership
from db.database import IS_POSTGRES, metadata, database
from utils.login_otp import TAG_LIKE


logger = logging.getLogger("accounts")


# ---------------------------------------------------------------------------
# Core account tables
# ---------------------------------------------------------------------------

shop_users = Table(
    "shop_users",
    metadata,
    Column("id", String(50), primary_key=True),
    Column("email", String(255), unique=True, nullable=False),
    Column("email_normalized", String(255), unique=True, nullable=False, index=True),
    Column("phone", String(32), nullable=True),
    Column("primary_role", String(50), nullable=False, server_default="customer"),
    Column("is_guest", Boolean, nullable=False, server_default="false"),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column("updated_at", DateTime(timezone=True), onupdate=func.now()),
)


shop_user_memberships = Table(
    "shop_user_memberships",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", String(50), nullable=False),
    Column("merchant_id", String(50), nullable=False),
    Column("role", String(50), nullable=False),  # customer | merchant_staff | admin
    Column("permissions", JSON, nullable=True),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column("updated_at", DateTime(timezone=True), onupdate=func.now()),
    UniqueConstraint("user_id", "merchant_id", name="uq_shop_user_memberships_user_merchant"),
)

shop_user_passwords = Table(
    "shop_user_passwords",
    metadata,
    Column("user_id", String(50), primary_key=True),
    # bcrypt hashes include salt and cost; keep as string.
    Column("password_hash", String(255), nullable=False),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column("updated_at", DateTime(timezone=True), onupdate=func.now()),
)


shop_login_otps = Table(
    "shop_login_otps",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    # email | sms | password | pwset. The last two are not codes: one row per counted password guess
    # (services/signin_attempt_limit.py). EVERY statement on this table names the channel it means.
    Column("channel", String(10), nullable=False),
    Column("email_normalized", String(255), nullable=True, index=True),
    Column("phone", String(32), nullable=True, index=True),
    # A keyed tag of the code (utils/login_otp.py), not the code.
    Column("otp_code", String(12), nullable=False),
    Column("ip_address", String(45), nullable=True),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("consumed_at", DateTime(timezone=True), nullable=True),
    Column("attempt_count", Integer, nullable=False, server_default="0"),
    Column("max_attempts", Integer, nullable=False, server_default="5"),
)


public_order_lookup_logs = Table(
    "public_order_lookup_logs",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ip_address", String(45), nullable=True, index=True),
    Column("email_normalized", String(255), nullable=True, index=True),
    Column("order_id", String(50), nullable=True, index=True),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
)

shop_browse_history_events = Table(
    "shop_browse_history_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", String(50), nullable=False, index=True),
    Column("product_id", String(255), nullable=False, index=True),
    Column("merchant_id", String(255), nullable=True, index=True),
    Column("title", Text, nullable=True),
    Column("price", Float, nullable=True),
    Column("currency", String(16), nullable=True),
    Column("image_url", Text, nullable=True),
    Column("description", Text, nullable=True),
    Column("brand", Text, nullable=True),
    Column("category", Text, nullable=True),
    Column("product_type", Text, nullable=True),
    Column("viewed_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
)


# ---------------------------------------------------------------------------
# Lightweight helpers (used by Accounts & Orders API)
# ---------------------------------------------------------------------------

def normalize_email(email: str) -> str:
    """Lowercase + trim email for consistent lookups."""
    return email.strip().lower()


async def sync_customer_auth_membership(
    user_row: dict,
    *,
    password_hash: Optional[str] = None,
) -> Optional[dict]:
    """
    Link a shop user to the canonical identity graph.

    This is best-effort during the transition so accounts auth does not go down
    if the additive auth_identity migration has not been applied yet.
    """
    try:
        user = dict(user_row or {})
        user_id = str(user.get("id") or "").strip()
        email = normalize_email(str(user.get("email") or user.get("email_normalized") or ""))
        if not user_id or not email:
            return None
        return await upsert_membership(
            email=email,
            membership_type="customer",
            role=str(user.get("primary_role") or "customer"),
            entity_id=user_id,
            status="inactive" if bool(user.get("is_guest")) else "active",
            full_name=None,
            password_hash=password_hash,
            credential_source="accounts_password" if password_hash else None,
            source="accounts_shop_user_sync",
        )
    except Exception as exc:
        logger.warning("[Accounts] Canonical customer membership sync skipped: %s", exc)
        return None


async def create_or_get_shop_user(email: str, phone: Optional[str] = None) -> dict:
    """
    Idempotently create a shop user for the given email.

    This does not touch the legacy `users` table.
    """
    norm = normalize_email(email)
    existing = await database.fetch_one(
        shop_users.select().where(shop_users.c.email_normalized == norm)
    )
    if existing:
        existing_dict = dict(existing)
        await sync_customer_auth_membership(existing_dict)
        return existing_dict

    import secrets

    user_id = f"u_{secrets.token_hex(8)}"
    now = datetime.utcnow()

    await database.execute(
        shop_users.insert().values(
            id=user_id,
            email=email,
            email_normalized=norm,
            phone=phone,
            primary_role="customer",
            is_guest=False,
            created_at=now,
            updated_at=now,
        )
    )

    created = await database.fetch_one(
        shop_users.select().where(shop_users.c.id == user_id)
    )
    user_dict = dict(created) if created else {
        "id": user_id,
        "email": email,
        "email_normalized": norm,
        "phone": phone,
        "primary_role": "customer",
        "is_guest": False,
    }
    await sync_customer_auth_membership(user_dict)
    return user_dict


async def record_public_lookup(ip: str, email_norm: str, order_id: str) -> None:
    """Insert a lightweight log row for public lookup rate limiting."""
    await database.execute(
        public_order_lookup_logs.insert().values(
            ip_address=ip,
            email_normalized=email_norm,
            order_id=order_id,
        )
    )


async def count_recent_public_lookup_by_ip(ip: str, window_seconds: int = 60) -> int:
    """Count recent lookups from a single IP."""
    since = datetime.utcnow() - timedelta(seconds=window_seconds)
    query = (
        public_order_lookup_logs.select()
        .with_only_columns(public_order_lookup_logs.c.id)
        .where(
            (public_order_lookup_logs.c.ip_address == ip)
            & (public_order_lookup_logs.c.created_at >= since)
        )
    )
    rows = await database.fetch_all(query)
    return len(rows)


async def count_recent_public_lookup_by_key(
    email_norm: str, order_id: str, window_seconds: int = 60
) -> int:
    """Count recent lookups for a specific (email, order_id) pair."""
    since = datetime.utcnow() - timedelta(seconds=window_seconds)
    query = (
        public_order_lookup_logs.select()
        .with_only_columns(public_order_lookup_logs.c.id)
        .where(
            (public_order_lookup_logs.c.email_normalized == email_norm)
            & (public_order_lookup_logs.c.order_id == order_id)
            & (public_order_lookup_logs.c.created_at >= since)
        )
    )
    rows = await database.fetch_all(query)
    return len(rows)


# ---------------------------------------------------------------------------
# Login codes: how often one may be guessed, and that it is used once
# ---------------------------------------------------------------------------
#
# Every submission, right or wrong, first takes one of the code's attempts, in one statement, BEFORE anything
# is compared. A code has max_attempts of them (5); a code out of attempts, expired, used or replaced by a newer
# one takes none. So concurrent submissions cannot be compared more often than the column says.
#
# What may be guessed is bounded per EMAIL as well, whatever number of codes it is sent: the sum of attempt_count over
# that email's recent codes. The same for the address that ASKED for the codes. Both sums are read under an advisory
# lock held to the end of the transaction that takes the attempt, so they are exact. Sends are counted the same way,
# per email, per address and over everyone, in the transaction that inserts the code.
#
# The address is the one our own load balancer saw (utils/edge_client_ip.py). The agent UI signs people in through its
# own server, so its users share an address: those limits are sized for that.
#
# A refused request counts nothing, so a limit that was reached is free again at most 70 minutes after the last one
# counted. Sessions already open, and signing in with a password, are not affected by these limits.
#
# A code whose email could not be delivered still counts as a send: every send is a call to the mail provider.
#
# The window is one hour plus a code's ten minutes: a guess made in the last hour was made on a code issued in
# the last 70 minutes, so the sum is never below the guesses of the last hour. Rows must live that long.
LOGIN_OTP_TTL_SECONDS = 600
LOGIN_OTP_GUESS_WINDOW_SECONDS = 3600 + LOGIN_OTP_TTL_SECONDS
LOGIN_OTP_GUESSES_PER_EMAIL = 20
LOGIN_OTP_GUESSES_PER_IP = 300
#: Codes sent. The two per-minute limits are the ones start_login always had.
LOGIN_OTP_SENDS_PER_EMAIL_MINUTE, LOGIN_OTP_SENDS_PER_EMAIL_HOUR = 6, 10
LOGIN_OTP_SENDS_PER_IP_MINUTE, LOGIN_OTP_SENDS_PER_IP_HOUR = 21, 100
LOGIN_OTP_SENDS_TOTAL_HOUR = 300

# The sums are read in a NEW statement after the lock, so each must see what the lock's last holder committed:
# READ COMMITTED. Set here, not assumed.
_LOGIN_OTP_ISOLATION_SQL = "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
_LOGIN_OTP_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '1s'"
_LOGIN_OTP_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(CAST(:key AS text), 0))"

# The newest is the highest id, not the latest created_at, which is the clock of whichever instance issued the code.
# Codes are issued under the email's lock.
_LATEST_LOGIN_OTP_SQL = """
    SELECT id, ip_address, (attempt_count < max_attempts AND consumed_at IS NULL
                            AND expires_at > clock_timestamp()) AS open
      FROM shop_login_otps
     WHERE channel = 'email' AND email_normalized = :email
     ORDER BY id DESC
     LIMIT 1
"""
_LATEST_LOGIN_OTP_SQL_SQLITE = """
    SELECT id, ip_address, (attempt_count < max_attempts AND consumed_at IS NULL
                            AND expires_at > datetime('now')) AS open
      FROM shop_login_otps
     WHERE channel = 'email' AND email_normalized = :email
     ORDER BY id DESC
     LIMIT 1
"""
_LOGIN_OTP_EMAIL_GUESSES_SQL = """
    SELECT COALESCE(SUM(attempt_count), 0) AS n FROM shop_login_otps
     WHERE channel = 'email' AND email_normalized = :email
       AND created_at > clock_timestamp() - (:window * INTERVAL '1 second')
"""
_LOGIN_OTP_EMAIL_GUESSES_SQL_SQLITE = """
    SELECT COALESCE(SUM(attempt_count), 0) AS n FROM shop_login_otps
     WHERE channel = 'email' AND email_normalized = :email
       AND created_at > datetime('now', '-' || :window || ' seconds')
"""
_LOGIN_OTP_IP_GUESSES_SQL = """
    SELECT COALESCE(SUM(attempt_count), 0) AS n FROM shop_login_otps
     WHERE channel = 'email' AND ip_address = :ip
       AND created_at > clock_timestamp() - (:window * INTERVAL '1 second')
"""
_LOGIN_OTP_IP_GUESSES_SQL_SQLITE = """
    SELECT COALESCE(SUM(attempt_count), 0) AS n FROM shop_login_otps
     WHERE channel = 'email' AND ip_address = :ip
       AND created_at > datetime('now', '-' || :window || ' seconds')
"""
_TAKE_LOGIN_OTP_ATTEMPT_SQL = """
    UPDATE shop_login_otps SET attempt_count = attempt_count + 1
     WHERE id = :id AND channel = 'email' AND attempt_count < max_attempts
       AND consumed_at IS NULL AND expires_at > clock_timestamp()
    RETURNING id, otp_code
"""
_TAKE_LOGIN_OTP_ATTEMPT_SQL_SQLITE = """
    UPDATE shop_login_otps SET attempt_count = attempt_count + 1
     WHERE id = :id AND channel = 'email' AND attempt_count < max_attempts
       AND consumed_at IS NULL AND expires_at > datetime('now')
    RETURNING id, otp_code
"""
_LOGIN_OTP_SENDS_SQL = """
    SELECT COUNT(*) AS total_hour,
           COALESCE(SUM(CASE WHEN email_normalized = :email THEN 1 ELSE 0 END), 0) AS email_hour,
           COALESCE(SUM(CASE WHEN email_normalized = :email
                              AND created_at > clock_timestamp() - INTERVAL '60 seconds' THEN 1 ELSE 0 END), 0) AS email_minute,
           COALESCE(SUM(CASE WHEN ip_address = :ip THEN 1 ELSE 0 END), 0) AS ip_hour,
           COALESCE(SUM(CASE WHEN ip_address = :ip
                              AND created_at > clock_timestamp() - INTERVAL '60 seconds' THEN 1 ELSE 0 END), 0) AS ip_minute
      FROM shop_login_otps
     WHERE channel = 'email' AND created_at > clock_timestamp() - INTERVAL '3600 seconds'
"""
_LOGIN_OTP_SENDS_SQL_SQLITE = """
    SELECT COUNT(*) AS total_hour,
           COALESCE(SUM(CASE WHEN email_normalized = :email THEN 1 ELSE 0 END), 0) AS email_hour,
           COALESCE(SUM(CASE WHEN email_normalized = :email
                              AND created_at > datetime('now', '-60 seconds') THEN 1 ELSE 0 END), 0) AS email_minute,
           COALESCE(SUM(CASE WHEN ip_address = :ip THEN 1 ELSE 0 END), 0) AS ip_hour,
           COALESCE(SUM(CASE WHEN ip_address = :ip
                              AND created_at > datetime('now', '-60 seconds') THEN 1 ELSE 0 END), 0) AS ip_minute
      FROM shop_login_otps
     WHERE channel = 'email' AND created_at > datetime('now', '-3600 seconds')
"""
_CONSUME_LOGIN_OTP_SQL = """
    UPDATE shop_login_otps SET consumed_at = clock_timestamp()
     WHERE id = :id AND channel = 'email' AND consumed_at IS NULL AND expires_at > clock_timestamp()
    RETURNING id
"""
_CONSUME_LOGIN_OTP_SQL_SQLITE = """
    UPDATE shop_login_otps SET consumed_at = datetime('now')
     WHERE id = :id AND channel = 'email' AND consumed_at IS NULL AND expires_at > datetime('now')
    RETURNING id
"""


async def login_otp_email_guesses(email_normalized: str) -> int:
    """Guesses made on this email's recent codes. Exact only under the email's lock."""
    sql = _LOGIN_OTP_EMAIL_GUESSES_SQL if IS_POSTGRES else _LOGIN_OTP_EMAIL_GUESSES_SQL_SQLITE
    return int(await database.fetch_val(sql, {"email": email_normalized, "window": LOGIN_OTP_GUESS_WINDOW_SECONDS}))


async def _login_otp_ip_guesses(ip: str) -> int:
    sql = _LOGIN_OTP_IP_GUESSES_SQL if IS_POSTGRES else _LOGIN_OTP_IP_GUESSES_SQL_SQLITE
    return int(await database.fetch_val(sql, {"ip": ip, "window": LOGIN_OTP_GUESS_WINDOW_SECONDS}))


async def _login_otp_begin() -> None:
    if IS_POSTGRES:
        await database.execute(_LOGIN_OTP_ISOLATION_SQL)
        await database.execute(_LOGIN_OTP_LOCK_TIMEOUT_SQL)


async def _login_otp_lock(key: str) -> None:
    """Held to the end of the transaction. Always in the order email, address, everyone: no cycle, no deadlock."""
    if IS_POSTGRES:
        await database.execute(_LOGIN_OTP_LOCK_SQL, {"key": f"login_otp:{key}"})


async def _login_otp_guessable(email_normalized: str) -> Optional[dict]:
    """The email's newest code when it may be guessed now, under every limit; else None."""
    latest = await database.fetch_one(
        _LATEST_LOGIN_OTP_SQL if IS_POSTGRES else _LATEST_LOGIN_OTP_SQL_SQLITE, {"email": email_normalized})
    if latest is None or not latest["open"]:
        return None
    if await login_otp_email_guesses(email_normalized) >= LOGIN_OTP_GUESSES_PER_EMAIL:
        return None
    if latest["ip_address"] and await _login_otp_ip_guesses(latest["ip_address"]) >= LOGIN_OTP_GUESSES_PER_IP:
        return None
    return latest


async def take_login_otp_attempt(email_normalized: str) -> Optional[dict]:
    """Take one attempt of the email's newest code: {"id", "otp_code"}, or None when there is none to take.

    The attempt is committed before the caller compares, so a wrong guess needs no second write. Raises on a
    database error or a lock not had in 1 s: the caller refuses the sign-in.
    """
    # First look, no lock: everything the locked part refuses is refused here too, so a request that cannot succeed
    # never waits for a lock or holds a connection.
    if await _login_otp_guessable(email_normalized) is None:
        return None
    async with database.transaction():
        await _login_otp_begin()
        await _login_otp_lock(f"email:{email_normalized}")
        latest = await _login_otp_guessable(email_normalized)
        if latest is None:
            return None
        if latest["ip_address"]:
            await _login_otp_lock(f"ip:{latest['ip_address']}")
            if await _login_otp_guessable(email_normalized) is None:
                return None
        taken = await database.fetch_all(
            _TAKE_LOGIN_OTP_ATTEMPT_SQL if IS_POSTGRES else _TAKE_LOGIN_OTP_ATTEMPT_SQL_SQLITE,
            {"id": latest["id"]})
        return {"id": taken[0]["id"], "otp_code": taken[0]["otp_code"]} if taken else None


async def consume_login_otp(otp_id: int) -> bool:
    """Use the code up. True for exactly one caller, ever; False when it is used or expired by now."""
    sql = _CONSUME_LOGIN_OTP_SQL if IS_POSTGRES else _CONSUME_LOGIN_OTP_SQL_SQLITE
    return len(await database.fetch_all(sql, {"id": otp_id})) == 1


async def _login_otp_send_refusal(email_normalized: str, ip: str) -> Optional[str]:
    """Which limit this send would pass: "email", "ip", "total", or None."""
    sql = _LOGIN_OTP_SENDS_SQL if IS_POSTGRES else _LOGIN_OTP_SENDS_SQL_SQLITE
    sent = await database.fetch_one(sql, {"email": email_normalized, "ip": ip})
    if sent["ip_minute"] >= LOGIN_OTP_SENDS_PER_IP_MINUTE or sent["ip_hour"] >= LOGIN_OTP_SENDS_PER_IP_HOUR:
        return "ip"
    if sent["email_minute"] >= LOGIN_OTP_SENDS_PER_EMAIL_MINUTE or sent["email_hour"] >= LOGIN_OTP_SENDS_PER_EMAIL_HOUR:
        return "email"
    # A code for an email out of guesses could not be used: refused here instead of being sent.
    if await login_otp_email_guesses(email_normalized) >= LOGIN_OTP_GUESSES_PER_EMAIL:
        return "email"
    return "total" if sent["total_hour"] >= LOGIN_OTP_SENDS_TOTAL_HOUR else None


async def issue_login_otp(*, email_normalized: str, ip: str, otp_code: str) -> Optional[str]:
    """Store a new code for the email, or say which limit refuses it ("email", "ip", "total").

    Says nothing about accounts: it reads this table only. Raises on a database error or a lock not had in 1 s.
    """
    # Cheap first look, no lock: a send over a limit is refused without waiting.
    refusal = await _login_otp_send_refusal(email_normalized, ip)
    if refusal:
        return refusal
    async with database.transaction():
        await _login_otp_begin()
        await _login_otp_lock(f"email:{email_normalized}")
        await _login_otp_lock(f"ip:{ip}")
        await _login_otp_lock("all")
        refusal = await _login_otp_send_refusal(email_normalized, ip)
        if refusal:
            return refusal
        now = datetime.now(timezone.utc)
        await database.execute(shop_login_otps.insert().values(
            channel="email",
            email_normalized=email_normalized,
            phone=None,
            otp_code=otp_code,
            ip_address=ip,
            created_at=now,
            expires_at=now + timedelta(seconds=LOGIN_OTP_TTL_SECONDS),
            attempt_count=0,
            max_attempts=5,
        ))
    return None


# Deletes tagged login codes past their use (jobs/login_otp_purge.py says why by expiry, and why only tags).
# ANY(ARRAY(...)), never IN (...): Postgres may run an IN subquery once per outer row (a nested loop), and one
# that locks then hands out new rows each time, past its LIMIT. An ARRAY subquery runs once.
_DELETE_EXPIRED_LOGIN_OTPS_SQL = """
    DELETE FROM shop_login_otps
     WHERE id = ANY(ARRAY(
            SELECT id FROM shop_login_otps
             WHERE otp_code LIKE :tag
               AND expires_at < clock_timestamp() - (:age * INTERVAL '1 second')
             ORDER BY expires_at
             LIMIT :limit
             FOR UPDATE SKIP LOCKED
           ))
    RETURNING id
"""
_DELETE_EXPIRED_LOGIN_OTPS_SQL_SQLITE = """
    DELETE FROM shop_login_otps
     WHERE id IN (
            SELECT id FROM shop_login_otps
             WHERE otp_code LIKE :tag
               AND expires_at < datetime('now', '-' || :age || ' seconds')
             ORDER BY expires_at
             LIMIT :limit
           )
    RETURNING id
"""
_LOGIN_OTP_PURGE_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '3s'"
#: Never delete a row sooner than this after its expiry: a deleted row gives back the guesses made on it. Ten
#: minutes more than the guess window needs: created_at and expires_at are the app's clock, the cutoff the database's.
LOGIN_OTP_MIN_AGE_SECONDS = LOGIN_OTP_GUESS_WINDOW_SECONDS - LOGIN_OTP_TTL_SECONDS + 600


async def delete_expired_login_otps(*, expired_seconds_ago: int, limit: int) -> int:
    """Delete at most `limit` tagged login codes that expired more than `expired_seconds_ago` ago."""
    values = {
        "tag": TAG_LIKE,
        "age": max(LOGIN_OTP_MIN_AGE_SECONDS, int(expired_seconds_ago)),
        "limit": max(1, min(int(limit), 1000)),
    }
    sql = _DELETE_EXPIRED_LOGIN_OTPS_SQL if IS_POSTGRES else _DELETE_EXPIRED_LOGIN_OTPS_SQL_SQLITE
    async with database.transaction():
        if IS_POSTGRES:  # rows are skipped, not waited for; this bounds a wait on the TABLE (a migration's lock)
            await database.execute(_LOGIN_OTP_PURGE_LOCK_TIMEOUT_SQL)
        return len(await database.fetch_all(sql, values))
