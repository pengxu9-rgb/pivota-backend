"""
Authentication API Routes
Clean and simple authentication system for Pivota
"""

import logging
import asyncio
import json
import os
import hashlib
from datetime import datetime, timedelta, timezone
from textwrap import dedent
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Depends, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr, field_validator

from config.platform import is_production
from config.settings import settings
from db.auth_identity import (
    PORTAL_TO_AUDIENCE,
    PORTAL_TO_MEMBERSHIP_TYPE,
    ensure_identity,
    get_active_membership_by_email,
    insert_credential_hash_if_absent,
    record_identity_event,
    upsert_credential_hash,
    upsert_membership,
    verify_identity_password,
)
from db.database import database
from utils.auth import (
    ADMIN_ROLES,
    hash_password,
    verify_password,
    create_access_token,
    get_current_user,
    optional_security,
    require_admin,
)
from utils.database_readiness import (
    DatabaseUnavailableError,
    database_unavailable_http_exception,
    ensure_database_ready,
)
from services.signin_guard import sign_in_guarded, too_many, unavailable, unencodable
from services import signin_attempt_limit
from utils.edge_client_ip import edge_client_ip
from utils.password_check import Busy, bcrypt_check, encodable, hash_in_thread, password_slot
from utils.transient_errors import is_asyncpg_busy_error

router = APIRouter(prefix="/api/auth", tags=["authentication"])
logger = logging.getLogger("auth_routes")
EMPLOYEE_AUTH_ROLES = {"super_admin", "admin", "employee", "outsourced"}
SUPPORTED_LOGIN_PORTALS = set(PORTAL_TO_MEMBERSHIP_TYPE)

# Backfills merchant_id onto a real, password-verified users-table row that
# has none set. Gated like _demo_employee_accounts() below: both conjuncts
# are re-checked on every call rather than baked into a module-level dict at
# import time, so a managed host that only resolves to production after
# `is_production()` re-reads the environment (or a DEMO_MERCHANT_ID set after
# import) still takes effect immediately. Note settings.enable_internal_demo_fixtures
# itself does NOT re-read the environment per call — it's a field on the
# process-wide `settings` singleton, resolved once at import — so flipping
# ENABLE_INTERNAL_DEMO_FIXTURES on a running process still requires a restart.
def _demo_merchant_ids() -> Dict[str, str]:
    if not settings.enable_internal_demo_fixtures:
        return {}
    if is_production():
        logger.warning(
            "[Auth] ENABLE_INTERNAL_DEMO_FIXTURES is set but the environment "
            "resolves to production; demo merchant_id backfill stays disabled"
        )
        return {}
    demo_merchant_id = os.getenv("DEMO_MERCHANT_ID", "").strip()
    if not demo_merchant_id:
        return {}
    return {"merchant@test.com": demo_merchant_id}

# Backward-compat shim for tests and historical imports.
# Some code/tests patch `routes.auth.require_admin_user`.
require_admin_user = require_admin


def _validate_password_strength(value: str) -> str:
    if len(value) < 8:
        raise ValueError('Password must be at least 8 characters long')
    if not any(c.isupper() for c in value):
        raise ValueError('Password must contain at least one uppercase letter')
    if not any(c.islower() for c in value):
        raise ValueError('Password must contain at least one lowercase letter')
    if not any(c.isdigit() for c in value):
        raise ValueError('Password must contain at least one digit')
    return value


def _validate_role_value(value: str) -> str:
    valid_roles = ['super_admin', 'admin', 'employee', 'outsourced', 'merchant', 'agent']
    if value not in valid_roles:
        raise ValueError(f'Invalid role. Must be one of: {", ".join(valid_roles)}')
    return value


# Roles a caller is allowed to hand themselves at registration time. Everything
# else in `_validate_role_value` is privileged -- `admin`/`super_admin` satisfy
# `ADMIN_ROLES` and `require_admin`, and `employee`/`outsourced` satisfy
# `require_employee` -- so those may only be granted by an authenticated admin.
# `/api/auth/register` is mounted unauthenticated, so without this split an
# anonymous caller could persist themselves an admin row and then log in.
SELF_SERVICE_REGISTRATION_ROLES = frozenset({"merchant", "agent"})


async def _optional_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(optional_security),
) -> Optional[Dict[str, Any]]:
    """Resolve the caller when a Bearer token is present; None when anonymous.

    A non-empty token that is presented must still be valid -- an unparseable or
    expired one raises 401 rather than silently degrading to the anonymous path.
    An EMPTY credential (`Authorization: Bearer `) is not a token at all:
    `HTTPBearer(auto_error=False)` yields None for it, so it takes the anonymous
    path. That is safe, because anonymous is the least-privileged caller here
    and still cannot self-assign a privileged role.
    """
    if credentials is None:
        return None
    return await get_current_user(credentials)


def _authorize_requested_role(role: str, caller: Optional[Dict[str, Any]]) -> None:
    """Reject any privileged role that the caller is not an admin to grant."""
    if role in SELF_SERVICE_REGISTRATION_ROLES:
        return
    if (caller or {}).get("role") in ADMIN_ROLES:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            f"Role '{role}' may only be granted by an authenticated admin. "
            "Self-service registration accepts: "
            + ", ".join(sorted(SELF_SERVICE_REGISTRATION_ROLES))
            + "."
        ),
    )

# Request/Response Models
class RegisterRequest(BaseModel):
    email: EmailStr
    password: str
    full_name: Optional[str] = None
    role: str = "employee"
    
    @field_validator('password')
    @classmethod
    def validate_password(cls, value: str) -> str:
        return _validate_password_strength(value)
    
    @field_validator('role')
    @classmethod
    def validate_role(cls, value: str) -> str:
        return _validate_role_value(value)

class LoginRequest(BaseModel):
    email: EmailStr
    password: str
    portal: Optional[str] = None

    @field_validator('portal')
    @classmethod
    def validate_portal(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        portal = value.strip().lower()
        if not portal:
            return None
        if portal not in SUPPORTED_LOGIN_PORTALS:
            raise ValueError(f'Invalid portal. Must be one of: {", ".join(sorted(SUPPORTED_LOGIN_PORTALS))}')
        return portal

class LoginResponse(BaseModel):
    success: bool
    token: str
    user: dict

class UserResponse(BaseModel):
    success: bool
    user: dict

class MessageResponse(BaseModel):
    success: bool
    message: str


def _normalize_email(raw_email: str) -> str:
    return (raw_email or "").strip().lower()


# Hardcoded demo employee logins for LOCAL DEVELOPMENT ONLY. These mint
# role=admin JWTs, and an admin JWT now reaches /admin/payment-issuers (PSP
# charge authority), so this lane must never be satisfiable in production.
# Two independent gates, both checked at request time:
#   1. ENABLE_INTERNAL_DEMO_FIXTURES must be explicitly true (off by default),
#      the same flag that gates the /auth/signin demo lane.
#   2. The resolved platform environment must not be production.
#      config.platform fails CLOSED to production on a managed host it cannot
#      classify, so an unlabeled deployment keeps this lane dark even with
#      the flag set.
_DEMO_EMPLOYEE_FIXTURES = {
    "employee@pivota.com": {
        "password": "Admin123!",
        "role": "admin",
        "full_name": "Pivota Employee",
    },
    "superadmin@pivota.com": {
        "password": "admin123",
        "role": "admin",
        "full_name": "Pivota Super Admin",
    },
}


def _demo_employee_accounts() -> Dict[str, Dict[str, str]]:
    if not settings.enable_internal_demo_fixtures:
        return {}
    if is_production():
        logger.warning(
            "[Auth] ENABLE_INTERNAL_DEMO_FIXTURES is set but the environment "
            "resolves to production; demo employee logins stay disabled"
        )
        return {}
    return _DEMO_EMPLOYEE_FIXTURES

_AUTH_DB_TIMEOUT_SECONDS = 5.0


async def _ensure_auth_database_ready() -> None:
    try:
        await ensure_database_ready(
            connect_timeout_seconds=2.0,
            probe_timeout_seconds=2.0,
            disconnect_timeout_seconds=1.0,
        )
    except DatabaseUnavailableError as exc:
        logger.warning(
            "[Auth] Database readiness failed phase=%s error=%s",
            exc.phase,
            exc.error_type,
        )
        raise database_unavailable_http_exception(retry_after_seconds=2) from exc


async def _auth_fetch_one(query: str, values: dict):
    for attempt in range(2):
        try:
            return await asyncio.wait_for(
                database.fetch_one(query=query, values=values),
                timeout=_AUTH_DB_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            raise database_unavailable_http_exception(retry_after_seconds=2) from exc
        except Exception as exc:
            if attempt == 0 and is_asyncpg_busy_error(exc):
                await _ensure_auth_database_ready()
                continue
            raise


async def _auth_execute(query: str, values: dict):
    for attempt in range(2):
        try:
            return await asyncio.wait_for(
                database.execute(query=query, values=values),
                timeout=_AUTH_DB_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            raise database_unavailable_http_exception(retry_after_seconds=2) from exc
        except Exception as exc:
            if attempt == 0 and is_asyncpg_busy_error(exc):
                await _ensure_auth_database_ready()
                continue
            raise


def _record_to_dict(record: Any) -> Optional[dict]:
    if not record:
        return None
    if isinstance(record, dict):
        return dict(record)
    try:
        return dict(record)
    except Exception:
        return {key: record[key] for key in getattr(record, "keys", lambda: [])()}


def _normalize_permissions(raw_permissions: Any) -> list:
    if raw_permissions is None:
        return []
    if isinstance(raw_permissions, list):
        return raw_permissions
    if isinstance(raw_permissions, str):
        try:
            parsed = json.loads(raw_permissions)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    try:
        return list(raw_permissions)
    except Exception:
        return []


async def _fetch_active_employee_identity(email: str) -> Optional[dict]:
    try:
        row = await _auth_fetch_one(
            """
            SELECT employee_id, name, email, password, role, status, permissions
            FROM employees
            WHERE LOWER(email) = LOWER(:email)
              AND COALESCE(status, 'active') = 'active'
            LIMIT 1
            """,
            {"email": email},
        )
    except Exception as exc:
        if "permissions" not in str(exc) and "employees" not in str(exc):
            raise
        try:
            row = await _auth_fetch_one(
                """
                SELECT employee_id, name, email, password, role, status
                FROM employees
                WHERE LOWER(email) = LOWER(:email)
                  AND COALESCE(status, 'active') = 'active'
                LIMIT 1
                """,
                {"email": email},
            )
        except Exception:
            return None

    employee = _record_to_dict(row)
    if not employee:
        return None
    employee["role"] = (employee.get("role") or "employee").strip().lower()
    if employee["role"] not in EMPLOYEE_AUTH_ROLES:
        return None
    employee["permissions"] = _normalize_permissions(employee.get("permissions"))
    return employee


def _verify_legacy_employee_password(plain_password: str, employee: Optional[dict]) -> bool:
    if not employee or not employee.get("password"):
        return False
    legacy_hash = hashlib.sha256(f"{plain_password}pivota_employee_salt_v1".encode()).hexdigest()
    return legacy_hash == employee.get("password")


async def _safe_verify_identity_password(email: str, plain_password: str) -> Optional[dict]:
    try:
        return await verify_identity_password(email, plain_password)
    except Exception as exc:
        logger.warning("[Auth] Canonical credential lookup skipped: %s", exc)
        return None


async def _safe_get_active_membership(email: str, membership_type: str) -> Optional[dict]:
    try:
        return await get_active_membership_by_email(
            email=email,
            membership_type=membership_type,
        )
    except Exception as exc:
        logger.warning("[Auth] Canonical membership lookup skipped: %s", exc)
        return None


async def _safe_upsert_membership(**kwargs) -> Optional[dict]:
    try:
        return await upsert_membership(**kwargs)
    except Exception as exc:
        logger.warning("[Auth] Canonical membership sync skipped: %s", exc)
        return None


async def _safe_upsert_credential_hash(
    *,
    identity_id: str,
    password_hash: str,
    source: str,
) -> None:
    try:
        await upsert_credential_hash(
            identity_id=identity_id,
            password_hash=password_hash,
            source=source,
        )
    except Exception as exc:
        logger.warning("[Auth] Canonical credential sync skipped: %s", exc)


async def _safe_insert_credential_hash_if_absent(
    *,
    identity_id: str,
    password_hash: str,
    source: str,
) -> None:
    try:
        await insert_credential_hash_if_absent(
            identity_id=identity_id,
            password_hash=password_hash,
            source=source,
        )
    except Exception as exc:
        logger.warning("[Auth] Canonical credential insert skipped: %s", exc)


async def _safe_ensure_identity(
    *,
    email: str,
    full_name: Optional[str] = None,
    status: str = "active",
) -> Optional[dict]:
    try:
        return await ensure_identity(email=email, full_name=full_name, status=status)
    except Exception as exc:
        logger.warning("[Auth] Canonical identity sync skipped: %s", exc)
        return None


async def _safe_record_identity_event(**kwargs) -> None:
    try:
        await record_identity_event(**kwargs)
    except Exception:
        pass


async def _resolve_agent_id_for_email(email: str) -> Optional[str]:
    """An agent whose address is `email`, by email match alone.

    Only for deciding whether to email a reset link to that mailbox (the reset
    flow then proves the mailbox). Never a login link: see _resolve_linked_agent_id.
    """
    try:
        row = await _auth_fetch_one(
            """
            SELECT agent_id
            FROM agents
            WHERE LOWER(COALESCE(email, owner_email, '')) = LOWER(:email)
            LIMIT 1
            """,
            {"email": email},
        )
    except Exception:
        try:
            row = await _auth_fetch_one(
                """
                SELECT agent_id
                FROM agents
                WHERE LOWER(COALESCE(owner_email, '')) = LOWER(:email)
                LIMIT 1
                """,
                {"email": email},
            )
        except Exception:
            row = None
    if not row:
        return None
    try:
        return str(row["agent_id"])
    except Exception:
        return None


async def _resolve_merchant_id_for_user(user: Optional[dict], email: str) -> Optional[str]:
    """The merchant this users row is linked to: users.merchant_id, nothing else.

    It used to fall back to `merchant_onboarding.contact_email`. Nothing proves a
    mailbox at /api/auth/register, so anyone could register a staff-onboarded
    merchant's contact address and log in with that merchant's id in a verified
    token. users.merchant_id is written only by the merchant's own signup, the
    Shopify claim, staff, or a merchant-portal password reset (which proves the
    mailbox, see _link_tenants_after_mailbox_proof). The demo map stays: it is
    off in production.
    """
    merchant_id = user.get("merchant_id") if user else None
    if merchant_id:
        return str(merchant_id)
    return _demo_merchant_ids().get(email)


# A membership written at most this long before its users row still counts as that
# row's: the users row's created_at is the database clock, the membership's the app's.
_MEMBERSHIP_CLOCK_SKEW = timedelta(seconds=60)


def _user_created_at(user: Optional[dict]) -> Optional[datetime]:
    try:
        value = (user or {}).get("created_at")
    except Exception:
        return None
    return value if isinstance(value, datetime) else None


def _membership_not_before(user: Optional[dict]) -> Optional[datetime]:
    created_at = _user_created_at(user)
    return created_at - _MEMBERSHIP_CLOCK_SKEW if created_at else None


def _as_aware_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _membership_predates_user(membership: Optional[dict], user: Optional[dict]) -> bool:
    """Whether `membership` was last written before this users row existed.

    Identities and memberships outlive a deleted users row, and /api/auth/register
    reuses the identity for the same email, so a stranger who registers that email
    again must not inherit the old account's merchant or agent membership.
    """
    floor = _membership_not_before(user)
    if not membership or floor is None:
        return False
    written = [
        _as_aware_utc(membership[key])
        for key in ("created_at", "updated_at")
        if isinstance(membership.get(key), datetime)
    ]
    return bool(written) and max(written) < _as_aware_utc(floor)


async def _resolve_linked_agent_id(user: Optional[dict], email: str) -> Optional[str]:
    """The agent this users row is linked to, or None.

    An agents row whose owner_email equals the login email is not, alone, proof the
    agent is this account's: staff create agents with an owner_email that has no
    users row (POST /agents/create), and /api/auth/register lets anyone create that
    users row without proving the mailbox. The link is an active agent membership,
    bound to that agent and written after this users row existed. Only flows that
    prove ownership write one: the agent's own registration (/agent/account/register
    creates the users row, the agent and the membership together), the
    password-verified merchant conversion, a password reset (mailbox proof), and the
    login that follows one of those.
    """
    if not user:
        return None
    from db.auth_identity import has_active_membership_for_entity

    try:
        rows = await database.fetch_all(
            """
            SELECT agent_id
            FROM agents
            WHERE LOWER(COALESCE(owner_email, '')) = LOWER(:email)
            ORDER BY created_at
            """,
            {"email": email},
        )
    except Exception:
        return None
    for row in rows or []:
        try:
            agent_id = str(dict(row)["agent_id"] or "")
        except Exception:
            continue
        if not agent_id:
            continue
        try:
            linked = await has_active_membership_for_entity(
                email=email,
                membership_type="agent",
                entity_id=agent_id,
                not_before=_membership_not_before(user),
            )
        except Exception:
            linked = False
        if linked:
            return agent_id
    return None


async def _email_claims_existing_tenant(
    email: str,
    *,
    check_users_and_merchant_contacts: bool = True,
) -> bool:
    """Whether `email` already belongs to someone: a login, an identity, a tenant, staff.

    Self-service registration does not prove the mailbox, so it must not create the
    users row (or set the identity's password) for an address that is already in use:
    - a users row at that address in ANY letter case (login matches case-insensitively,
      so a second row at `victim@x` next to `Victim@x` shares the victim's identity);
    - a canonical identity with a live tenant membership (an active merchant, agent
      or employee membership): register would otherwise set that identity's password
      and inherit the membership. A buyer-only identity (a `customer` membership, a
      backfilled shop password) or one whose memberships are all inactive (its users
      row was deleted) is not a tenant: it may register, and login ignores a merchant
      or agent membership older than the new users row;
    - an agent owner, a non-deleted merchant contact, or an employees row of ANY
      status (an inactive employee can be reactivated after the address was taken,
      which is what PUT /merchant/profile, `_login_email_claimed_by`, checks too).
    The owner of such an address signs in, or resets the password from the portal,
    which emails the link to that mailbox. Fails closed: an unanswerable lookup
    refuses the registration.

    `check_users_and_merchant_contacts=False` skips the users and merchant-contact
    arms, for a caller that has already resolved both itself (merchant onboarding).
    """
    users_arm = ("SELECT 1 FROM users WHERE LOWER(email) = LOWER(:email) LIMIT 1", None)
    merchant_contact_arm = (
        """
        SELECT 1 FROM merchant_onboarding
        WHERE LOWER(COALESCE(contact_email, '')) = LOWER(:email)
          AND COALESCE(status, '') != 'deleted'
        LIMIT 1
        """,
        None,
    )
    employee_arm = ("SELECT 1 FROM employees WHERE LOWER(TRIM(email)) = LOWER(:email) LIMIT 1", None)
    checks = (
        *((users_arm,) if check_users_and_merchant_contacts else ()),
        (
            """
            SELECT 1 FROM auth_identities i
            JOIN auth_memberships m ON m.identity_id = i.identity_id
            WHERE i.email_normalized = LOWER(:email)
              AND m.status = 'active'
              AND m.membership_type IN ('merchant', 'agent', 'employee')
            LIMIT 1
            """,
            None,
        ),
        (
            # Legacy agents rows carry the address in `email`, newer ones in owner_email.
            """
            SELECT 1 FROM agents
            WHERE LOWER(COALESCE(owner_email, '')) = LOWER(:email)
               OR LOWER(COALESCE(email, '')) = LOWER(:email)
            LIMIT 1
            """,
            "SELECT 1 FROM agents WHERE LOWER(COALESCE(owner_email, '')) = LOWER(:email) LIMIT 1",
        ),
        *((merchant_contact_arm,) if check_users_and_merchant_contacts else ()),
        employee_arm,
    )
    for query, fallback in checks:
        for attempt in (query, fallback):
            if attempt is None:
                continue
            try:
                row = await database.fetch_one(attempt, {"email": email})
                break
            except Exception:
                continue
        else:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Registration is temporarily unavailable; try again shortly.",
            )
        if row:
            return True
    return False


EMAIL_ALREADY_REGISTERED_DETAIL = (
    "Email already registered. Sign in, or reset your password from the portal to continue."
)


def _fallback_membership(
    *,
    email: str,
    membership_type: str,
    role: str,
    entity_id: str,
    full_name: Optional[str],
    permissions: Optional[list] = None,
) -> dict:
    identity_id = f"legacy:{email}"
    return {
        "membership_id": f"legacy:{membership_type}:{entity_id}",
        "identity_id": identity_id,
        "membership_type": membership_type,
        "role": role,
        "status": "active",
        "entity_id": str(entity_id),
        "permissions": permissions or [],
        "identity": {
            "identity_id": identity_id,
            "email": email,
            "email_normalized": email,
            "full_name": full_name,
            "status": "active",
        },
    }


def _claims_for_membership(membership: dict) -> dict:
    membership_type = membership.get("membership_type")
    entity_id = str(membership.get("entity_id") or "")
    claims = {
        "membership_id": membership.get("membership_id"),
        "membership_type": membership_type,
        "role": membership.get("role"),
        "aud": PORTAL_TO_AUDIENCE.get(membership_type, membership_type),
        "scope": membership_type,
    }
    if membership_type == "employee":
        claims["employee_id"] = entity_id
    elif membership_type == "merchant":
        claims["merchant_id"] = entity_id
    elif membership_type == "agent":
        claims["agent_id"] = entity_id
    permissions = _normalize_permissions(membership.get("permissions"))
    if permissions:
        claims["permissions"] = permissions
    return claims


def _is_non_staff_account_role(role: Optional[str]) -> bool:
    """A users row owned by another portal (merchant, agent, buyer, ...).

    Its password_hash is that account's password, never evidence of who holds
    the employees row at the same address: a merchant can move its login email
    onto an address without proving it owns the mailbox.
    """
    role = (role or "").strip().lower()
    return bool(role) and role not in EMPLOYEE_AUTH_ROLES


async def _sync_employee_auth_user(
    *,
    employee: dict,
    plain_password: Optional[str] = None,
) -> bool:
    """Make the users row at the employee's address a staff login.

    With `plain_password` (a password proven for the employee) the row is
    upserted with that password. Without one, the existing row keeps its
    password_hash, so it may only be promoted if it is already a staff row: a
    merchant/agent row would become staff while still opening with the
    merchant/agent's own password. Returns False when it refuses.
    """
    password_hash = await hash_in_thread(plain_password) if plain_password else None
    values = {
        "email": _normalize_email(employee["email"]),
        "password_hash": password_hash,
        "full_name": employee.get("name") or _normalize_email(employee["email"]).split("@")[0],
        "role": employee["role"],
    }
    if not password_hash:
        existing = _record_to_dict(
            await _auth_fetch_one(
                "SELECT role FROM users WHERE LOWER(email) = LOWER(:email) LIMIT 1",
                {"email": values["email"]},
            )
        )
        if existing and _is_non_staff_account_role(existing.get("role")):
            logger.warning(
                "[Auth] Refused to promote %s users row at %s to employee role %s "
                "without a password proven for the employee",
                existing.get("role"),
                values["email"],
                employee["role"],
            )
            await _safe_record_identity_event(
                event_type="employee_promotion_refused",
                email=values["email"],
                details={
                    "users_role": existing.get("role"),
                    "employee_id": str(employee.get("employee_id") or ""),
                    "reason": "password_not_proven_for_employee",
                },
            )
            return False
        # The same refusal in the statement itself, so a row that becomes
        # non-staff between the read above and this write is not promoted. The
        # role list is EMPLOYEE_AUTH_ROLES spelled as a literal (so the static
        # PREPARE sweep can plan it); a test pins the two equal.
        await _auth_execute(
            """
            UPDATE users
            SET full_name = :full_name,
                role = :role,
                active = TRUE,
                merchant_id = NULL
            WHERE LOWER(email) = LOWER(:email)
              AND LOWER(COALESCE(role, '')) IN ('', 'admin', 'employee', 'outsourced', 'super_admin')
            """,
            values,
        )
    else:
        await _auth_execute(
            """
            INSERT INTO users (email, password_hash, full_name, role, active, merchant_id)
            VALUES (:email, :password_hash, :full_name, :role, TRUE, NULL)
            ON CONFLICT (email) DO UPDATE SET
                password_hash = COALESCE(:password_hash, users.password_hash),
                full_name = EXCLUDED.full_name,
                role = EXCLUDED.role,
                active = TRUE,
                merchant_id = NULL
            """,
            values,
        )

    await _safe_upsert_membership(
        email=values["email"],
        membership_type="employee",
        role=employee["role"],
        entity_id=str(employee.get("employee_id") or ""),
        status="active",
        permissions=employee.get("permissions"),
        full_name=values["full_name"],
        password_hash=password_hash,
        credential_source="employee_login" if password_hash else None,
        source="employees_login_sync",
    )
    return True


def _build_employee_login_response(
    *,
    user_id: str,
    email: str,
    full_name: str,
    role: str,
    employee_id: Optional[str] = None,
    permissions: Optional[list] = None,
) -> LoginResponse:
    token_data = {
        "sub": email,
        "user_id": user_id,
        "email": email,
        "role": role,
    }
    if employee_id:
        token_data["employee_id"] = employee_id
    if permissions:
        token_data["permissions"] = permissions

    user_response = {
        "id": user_id,
        "email": email,
        "full_name": full_name,
        "role": role,
    }
    if employee_id:
        user_response["employee_id"] = employee_id
    if permissions:
        user_response["permissions"] = permissions

    return LoginResponse(
        success=True,
        token=create_access_token(token_data),
        user=user_response,
    )


async def _legacy_employee_login_response(normalized_email: str, password: str) -> Optional[LoginResponse]:
    try:
        employee = await _auth_fetch_one(
            """
                SELECT employee_id, name, email, password, role
                FROM employees
                WHERE email = :email AND status = 'active'
            """,
            {"email": normalized_email},
        )
    except Exception as exc:
        if "employees" not in str(exc):
            raise
        employee = None

    if employee:
        import hashlib

        employee_row = dict(employee)
        salt = "pivota_employee_salt_v1"
        hashed_input = hashlib.sha256(f"{password}{salt}".encode()).hexdigest()
        if employee_row.get("password") and hashed_input == employee_row["password"]:
            return _build_employee_login_response(
                user_id=str(employee_row["employee_id"]),
                employee_id=str(employee_row["employee_id"]),
                email=str(employee_row["email"]),
                full_name=str(employee_row.get("name") or employee_row["email"]),
                role=str(employee_row["role"]),
            )

    demo = _demo_employee_accounts().get(normalized_email)
    if demo and password == demo["password"]:
        return _build_employee_login_response(
            user_id=normalized_email,
            email=normalized_email,
            full_name=demo["full_name"],
            role=demo["role"],
        )

    return None


def _portal_reset_base_url(portal: Optional[str]) -> Optional[str]:
    """Reset-link base URL for an explicitly-requested portal, or None.

    A single email can be both an employee and a merchant, so the portal the
    request actually came from is the only reliable signal for where to send
    the reset link. Returns None when no (or an unknown) portal is supplied so
    the caller can fall back to legacy role-based inference.
    """
    if portal == "employee":
        return getattr(settings, "employee_portal_base_url", "https://employee.pivota.cc")
    if portal == "agent":
        return getattr(settings, "agent_portal_base_url", "https://developer.pivota.cc")
    if portal == "merchant":
        return getattr(settings, "merchant_portal_base_url", "https://merchant.pivota.cc")
    return None


async def _ensure_password_reset_tokens_table() -> None:
    """Create the reset-token table if missing and ensure the portal column.

    Idempotent; safe to call on every forgot/reset request. The portal column
    records which portal minted a token so the reset can be scoped to an active
    membership for that portal.
    """
    try:
        await database.execute(
            """
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                token VARCHAR(255) PRIMARY KEY,
                user_email VARCHAR(255) NOT NULL,
                expires_at TIMESTAMP NOT NULL,
                used BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    except Exception:
        pass  # Table might already exist
    try:
        await database.execute(
            "ALTER TABLE password_reset_tokens ADD COLUMN IF NOT EXISTS portal VARCHAR(32)"
        )
    except Exception:
        pass  # Column might already exist


async def _email_has_portal_membership(
    portal: str,
    email: str,
    user: Optional[dict],
    employee_identity: Optional[dict],
) -> bool:
    """Whether `email` has an active membership for `portal`.

    Mirrors the signals the login flow trusts (canonical membership rows plus
    the legacy employees / users.role / merchant_onboarding fallbacks) so the
    reset flow can neither issue nor redeem a link for a portal the account
    does not belong to.
    """
    membership_type = PORTAL_TO_MEMBERSHIP_TYPE.get(portal)
    if not membership_type:
        return False
    if await _safe_get_active_membership(email, membership_type):
        return True

    role = ((user or {}).get("role") or "").strip().lower()
    if membership_type == "employee":
        return bool(employee_identity) or role in EMPLOYEE_AUTH_ROLES
    if membership_type == "merchant":
        if role == "merchant":
            return True
        merchant = await database.fetch_one(
            """
            SELECT merchant_id FROM merchant_onboarding
            WHERE LOWER(contact_email) = LOWER(:email)
              AND COALESCE(status, '') != 'deleted'
            LIMIT 1
            """,
            {"email": email},
        )
        return bool(merchant)
    if membership_type == "agent":
        if role == "agent":
            return True
        return bool(await _resolve_agent_id_for_email(email))
    return False


def _send_reset_password_email(email: str, reset_link: str) -> None:
    """
    Best-effort email sender for password reset links.

    Uses Amazon SES by default (see utils.email_sender). Failures are logged but never
    propagated to the caller (to avoid leaking account existence).
    """
    from_email = getattr(settings, "from_email", "noreply@pivota.ai")

    subject = "Reset your Pivota password"
    text_content = (
        "You requested to reset your password.\n\n"
        f"Click the link below to choose a new password:\n{reset_link}\n\n"
        "This link will expire in 1 hour. "
        "If you did not request a password reset, you can ignore this email."
    )
    html_content = dedent(
        f"""
        <p>You requested to reset your password.</p>
        <p>
          Click the link below to choose a new password:<br/>
          <a href="{reset_link}">{reset_link}</a>
        </p>
        <p>This link will expire in 1 hour.</p>
        <p>If you did not request a password reset, you can ignore this email.</p>
        """
    ).strip()

    try:
        from utils.email_sender import send_email, mask_email

        res = send_email(
            to_email=email,
            subject=subject,
            text_body=text_content,
            html_body=html_content,
            from_email=from_email,
            from_name="Pivota",
            tags={"type": "reset_password"},
        )
        if not getattr(res, "ok", False):
            logger.warning(
                "[Auth] Reset-password email delivery failed provider=%s error=%s to=%s",
                getattr(res, "provider", None),
                getattr(res, "error", None),
                mask_email(email),
            )
    except Exception as exc:
        logger.warning("[Auth] Reset-password email send raised error=%s", type(exc).__name__)

@router.post("/register", response_model=MessageResponse)
async def register(
    data: RegisterRequest,
    caller: Optional[Dict[str, Any]] = Depends(_optional_current_user),
    request: Request = None,
):
    """
    Register a new user

    - **email**: Valid email address
    - **password**: At least 8 characters, with uppercase, lowercase, and digit
    - **full_name**: Optional full name
    - **role**: `merchant` or `agent` for self-service registration. The
      privileged roles (`super_admin`, `admin`, `employee`, `outsourced`) --
      including the `employee` default -- require an admin Bearer token.
    """
    try:
        _authorize_requested_role(data.role, caller)
        normalized_email = _normalize_email(data.email)
        # Check if user already exists
        query = "SELECT id FROM users WHERE LOWER(email) = LOWER(:email)"
        existing_user = await database.fetch_one(query=query, values={"email": normalized_email})
        
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email already registered"
            )
        # An address that already names an agent owner, a merchant contact or an
        # employee belongs to someone; nothing here proves this caller reads it.
        if await _email_claims_existing_tenant(normalized_email):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=EMAIL_ALREADY_REGISTERED_DETAIL,
            )
        
        # Hash password: off the event loop, and only so many at once for one address.
        if not encodable(data.password):
            raise unencodable()
        try:
            async with password_slot(edge_client_ip(request) if request else "unknown"):
                password_hash = await hash_in_thread(data.password)
        except Busy:
            raise unavailable()
        
        # Insert user
        query = """
            INSERT INTO users (email, password_hash, full_name, role)
            VALUES (:email, :password_hash, :full_name, :role)
            RETURNING id
        """
        values = {
            "email": normalized_email,
            "password_hash": password_hash,
            "full_name": data.full_name or normalized_email.split('@')[0],
            "role": data.role
        }
        
        user_id = await database.fetch_val(query=query, values=values)
        identity = await _safe_ensure_identity(
            email=normalized_email,
            full_name=values["full_name"],
            status="active",
        )
        if identity:
            # Insert only: registration never replaces an identity's password. The
            # refusal above already turned away an identity that has one; this
            # keeps a concurrent writer's credential too.
            await _safe_insert_credential_hash_if_absent(
                identity_id=identity["identity_id"],
                password_hash=password_hash,
                source="api_auth_register",
            )
        
        return MessageResponse(
            success=True,
            message=f"User registered successfully with role: {data.role}"
        )
        
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Registration failed: {str(e)}"
        )

@router.post("/login", response_model=LoginResponse)
async def login_limited(data: LoginRequest, request: Request):
    """
    Login with email and password
    
    - **email**: User's email
    - **password**: User's password
    
    Returns JWT token and user information
    """
    await _ensure_auth_database_ready()
    return await sign_in_guarded(
        request, account=_normalize_email(data.email), password=data.password,
        sign_in=lambda attempt: login(data, attempt))


async def login(data: LoginRequest, attempt=None):
    """The sign-in itself, uncounted: login_limited is the route. Two bcrypts for every address, real or not."""
    try:
        await _ensure_auth_database_ready()
        normalized_email = _normalize_email(data.email)
        requested_portal = data.portal
        requested_membership_type = (
            PORTAL_TO_MEMBERSHIP_TYPE[requested_portal]
            if requested_portal
            else None
        )
        employee_identity = await _fetch_active_employee_identity(normalized_email)
        canonical_identity = await _safe_verify_identity_password(normalized_email, data.password)

        # Find user by email
        query = """
            SELECT id, email, password_hash, full_name, role, active, merchant_id, created_at
            FROM users
            WHERE LOWER(email) = LOWER(:email)
            ORDER BY id
            LIMIT 1
        """
        user = _record_to_dict(await _auth_fetch_one(query, {"email": normalized_email}))

        # Compared before anything is decided, so an unknown address costs what a known one does.
        verified_with_user_password = await bcrypt_check(
            data.password, (user or {}).get("password_hash"), verify_password)

        if not user and not employee_identity:
            legacy_response = await _legacy_employee_login_response(normalized_email, data.password)
            if legacy_response is not None and not requested_portal:
                return legacy_response
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password"
            )

        user_role = (user.get("role") if user else "") or ""
        user_role = user_role.strip().lower()
        verified_with_employee_password = (
            bool(employee_identity)
            and not verified_with_user_password
            and _verify_legacy_employee_password(data.password, employee_identity)
        )
        
        if not canonical_identity and not verified_with_user_password and not verified_with_employee_password:
            legacy_response = await _legacy_employee_login_response(normalized_email, data.password)
            if legacy_response is not None and not requested_portal:
                return legacy_response
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password"
            )

        signin_attempt_limit.proven(attempt)

        # An employees row is matched by email alone. When the users row at that
        # address belongs to another portal (a merchant can move its login email
        # onto any free address without proving the mailbox), the password that
        # just verified is that account's password, not the employee's. Unless
        # the password is the employee's own legacy password, the employees row
        # is not this caller's: log in as the account the password belongs to,
        # and do not promote it. An active employee membership is no proof:
        # backfills and employees_create write one with no users row at the
        # address, so whoever later creates that users row would inherit it.
        if (
            employee_identity
            and user
            and _is_non_staff_account_role(user_role)
            and not _verify_legacy_employee_password(data.password, employee_identity)
        ):
            logger.warning(
                "[Auth] Ignoring employees row at %s for a %s login: password not proven for the employee",
                normalized_email,
                user_role,
            )
            await _safe_record_identity_event(
                event_type="employee_promotion_refused",
                email=normalized_email,
                details={
                    "users_role": user_role,
                    "employee_id": str(employee_identity.get("employee_id") or ""),
                    "reason": "password_not_proven_for_employee",
                    "source": "login",
                },
            )
            employee_identity = None

        # Check if user is active. An active employee row can repair a stale or
        # deactivated users row created by another portal.
        if user and not user['active'] and not employee_identity:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account has been deactivated"
            )

        if employee_identity:
            try:
                await _sync_employee_auth_user(
                    employee=employee_identity,
                    plain_password=data.password if (not user or verified_with_employee_password) else None,
                )
            except Exception as exc:
                logger.warning("[Auth] Failed to sync employee auth user: %s", exc)
            if verified_with_user_password and user and user.get("password_hash"):
                await _safe_upsert_membership(
                    email=normalized_email,
                    membership_type="employee",
                    role=employee_identity["role"],
                    entity_id=str(employee_identity.get("employee_id") or ""),
                    status="active",
                    permissions=employee_identity.get("permissions"),
                    full_name=employee_identity.get("name"),
                    password_hash=user["password_hash"],
                    credential_source="users_login",
                    source="employees_login_sync",
                )

        # Tenant links come from stored, proven links only, never from an email
        # match: see _resolve_merchant_id_for_user and _resolve_linked_agent_id.
        merchant_id = await _resolve_merchant_id_for_user(user, normalized_email)
        agent_id = (
            await _resolve_linked_agent_id(user, normalized_email)
            if user_role == "agent"
            else None
        )

        if canonical_identity and user and user.get("password_hash") and not verified_with_user_password:
            await _safe_upsert_credential_hash(
                identity_id=canonical_identity["identity_id"],
                password_hash=user["password_hash"],
                source="users_login_reconcile",
            )

        if verified_with_user_password and user and user.get("password_hash"):
            membership_type = user_role if user_role in {"merchant", "agent"} else "employee"
            entity_id = (
                employee_identity.get("employee_id")
                if user_role in EMPLOYEE_AUTH_ROLES and employee_identity
                else merchant_id if user_role == "merchant"
                else agent_id if user_role == "agent"
                else str(user.get("id"))
            )
            if entity_id:
                seeded = await _safe_upsert_membership(
                    email=normalized_email,
                    membership_type=membership_type,
                    role=user_role,
                    entity_id=str(entity_id),
                    status="active" if user.get("active") is not False else "inactive",
                    permissions=employee_identity.get("permissions") if employee_identity else None,
                    full_name=employee_identity.get("name") if employee_identity else user.get("full_name"),
                    password_hash=user["password_hash"],
                    credential_source="users_login",
                    source="users_login_sync",
                )
                if seeded:
                    canonical_identity = seeded.get("identity")

        if user_role == "merchant" and merchant_id:
            await _safe_upsert_membership(
                email=normalized_email,
                membership_type="merchant",
                role="merchant",
                entity_id=merchant_id,
                status="active" if user and user.get("active") is not False else "inactive",
                full_name=user.get("full_name") if user else None,
                source="users_login_sync",
            )
        elif user_role == "agent" and agent_id:
            await _safe_upsert_membership(
                email=normalized_email,
                membership_type="agent",
                role="agent",
                entity_id=agent_id,
                status="active" if user and user.get("active") is not False else "inactive",
                full_name=user.get("full_name") if user else None,
                source="users_login_sync",
            )

        # Update last login
        if user:
            update_query = """
                UPDATE users
                SET last_login = :last_login
                WHERE id = :user_id
            """
            await _auth_execute(update_query, {"last_login": datetime.utcnow(), "user_id": user['id']})

        inferred_membership_type = requested_membership_type
        if not inferred_membership_type:
            if employee_identity:
                inferred_membership_type = "employee"
            elif user_role in {"merchant", "agent"}:
                inferred_membership_type = user_role
            elif user_role in EMPLOYEE_AUTH_ROLES:
                inferred_membership_type = "employee"

        membership = None
        if inferred_membership_type:
            membership = await _safe_get_active_membership(
                normalized_email,
                inferred_membership_type,
            )
            if (
                inferred_membership_type in {"merchant", "agent"}
                and _membership_predates_user(membership, user)
            ):
                # Left by an earlier account at this email; this users row is newer.
                await _safe_record_identity_event(
                    event_type="stale_membership_ignored",
                    email=normalized_email,
                    details={
                        "membership_type": inferred_membership_type,
                        "entity_id": str(membership.get("entity_id") or ""),
                        "source": "login",
                    },
                )
                membership = None
            elif (
                membership
                and inferred_membership_type == "employee"
                and user
                and _is_non_staff_account_role(user_role)
                and not employee_identity
            ):
                # A merchant/agent users row whose password was not proven for an
                # active employee: an employee membership at this address is not
                # this caller's to use (see the guard above).
                await _safe_record_identity_event(
                    event_type="employee_promotion_refused",
                    email=normalized_email,
                    details={
                        "users_role": user_role,
                        "employee_id": str(membership.get("entity_id") or ""),
                        "reason": "password_not_proven_for_employee",
                        "source": "login_membership",
                    },
                )
                membership = None

        if not membership and inferred_membership_type == "employee" and employee_identity:
            membership = _fallback_membership(
                email=normalized_email,
                membership_type="employee",
                role=employee_identity["role"],
                entity_id=str(employee_identity.get("employee_id") or ""),
                full_name=employee_identity.get("name"),
                permissions=employee_identity.get("permissions") or [],
            )
        elif not membership and inferred_membership_type == "merchant" and user_role == "merchant" and merchant_id:
            membership = _fallback_membership(
                email=normalized_email,
                membership_type="merchant",
                role="merchant",
                entity_id=merchant_id,
                full_name=user.get("full_name") if user else None,
            )
        elif not membership and inferred_membership_type == "agent" and user_role == "agent" and agent_id:
            membership = _fallback_membership(
                email=normalized_email,
                membership_type="agent",
                role="agent",
                entity_id=agent_id,
                full_name=user.get("full_name") if user else None,
            )

        if requested_portal and not membership:
            await _safe_record_identity_event(
                event_type="portal_membership_denied",
                email=normalized_email,
                details={"portal": requested_portal, "reason": "missing_active_membership"},
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"No active {requested_portal} membership for this account",
            )

        if not membership:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No active portal membership for this account",
            )

        identity = membership.get("identity") or {}
        identity_id = str(identity.get("identity_id") or f"legacy:{normalized_email}")
        effective_email = _normalize_email(identity.get("email") or normalized_email)
        effective_name = identity.get("full_name") or (
            employee_identity.get("name") if employee_identity else user.get("full_name") if user else None
        )
        membership_claims = _claims_for_membership(membership)

        # Create JWT token
        token_data = {
            "sub": identity_id,
            "identity_id": identity_id,
            "user_id": str(user['id']) if user else identity_id,
            "email": effective_email,
            "role": membership_claims["role"],
            **membership_claims,
        }

        token = create_access_token(token_data)
        
        user_response = {
            "id": identity_id,
            "identity_id": identity_id,
            "email": effective_email,
            "full_name": effective_name,
            "role": membership_claims["role"],
            "membership_type": membership_claims["membership_type"],
        }
        for key in ("employee_id", "merchant_id", "agent_id", "permissions", "membership_id"):
            if key in token_data and token_data[key]:
                user_response[key] = token_data[key]
        
        return LoginResponse(
            success=True,
            token=token,
            user=user_response
        )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Login failed: {str(e)}"
        )

@router.get("/me", response_model=UserResponse)
async def get_me(current_user: dict = Depends(get_current_user)):
    """
    Get current user information
    
    Requires Authorization header with Bearer token
    """
    try:
        # Fetch fresh user data from database
        # Tokens in this system use the email as the primary subject (`sub`)
        # so we look up the user record by email instead of a numeric ID.
        query = """
            SELECT id, email, full_name, role, created_at, last_login
            FROM users
            WHERE email = :email AND active = true
        """
        user = await database.fetch_one(
            query=query,
            values={"email": current_user["email"]}
        )
        
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found"
            )
        
        return UserResponse(
            success=True,
            user={
                "id": str(user['id']),
                "email": user['email'],
                "full_name": user['full_name'],
                "role": user['role'],
                "created_at": user['created_at'].isoformat() if user['created_at'] else None,
                "last_login": user['last_login'].isoformat() if user['last_login'] else None
            }
        )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch user: {str(e)}"
        )

@router.post("/logout", response_model=MessageResponse)
async def logout(current_user: dict = Depends(get_current_user)):
    """
    Logout (client-side token removal)
    
    In a JWT system, logout is primarily handled client-side by removing the token.
    This endpoint exists for consistency and future token blacklisting if needed.
    """
    return MessageResponse(
        success=True,
        message="Logged out successfully"
    )

@router.get("/test")
async def test_auth():
    """Test if auth API is accessible"""
    return {
        "success": True,
        "message": "Authentication API is running",
        "endpoints": {
            "register": "POST /api/auth/register",
            "login": "POST /api/auth/login",
            "me": "GET /api/auth/me (requires Authorization header)",
            "logout": "POST /api/auth/logout (requires Authorization header)"
        },
        "employee_roles": {
            "super_admin": "Complete control over the system",
            "admin": "Manage merchants, agents, and most settings",
            "employee": "View and basic operations",
            "outsourced": "Limited read-only access"
        }
    }


# ============================================================================
# Password Management
# ============================================================================

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str
    
    @field_validator('new_password')
    @classmethod
    def validate_new_password(cls, value: str) -> str:
        return _validate_password_strength(value)

class ForgotPasswordRequest(BaseModel):
    email: EmailStr
    portal: Optional[str] = None

    @field_validator('portal')
    @classmethod
    def validate_portal(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        portal = value.strip().lower()
        if not portal:
            return None
        if portal not in SUPPORTED_LOGIN_PORTALS:
            raise ValueError(f'Invalid portal. Must be one of: {", ".join(sorted(SUPPORTED_LOGIN_PORTALS))}')
        return portal

class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str
    
    @field_validator('new_password')
    @classmethod
    def validate_new_password(cls, value: str) -> str:
        return _validate_password_strength(value)


@router.post("/change-password", response_model=MessageResponse)
async def change_password_limited(
    request: Request,
    data: ChangePasswordRequest,
    current_user: dict = Depends(get_current_user)
):
    """Change the signed-in user's password. See change_password()."""
    if not encodable(data.current_password, data.new_password):
        raise unencodable()
    return await change_password(data, current_user, address=edge_client_ip(request))


async def change_password(data: ChangePasswordRequest, current_user: dict, address: str = "unknown"):
    """
    Change password for authenticated user
    Requires current password for verification
    """
    try:
        # Get user from database
        rows = await database.fetch_all(
            "SELECT id, email, password_hash, role FROM users WHERE LOWER(email) = LOWER(:email)",
            {"email": current_user["email"]}
        )
        
        if not rows:
            raise HTTPException(status_code=404, detail="User not found")
        if len(rows) > 1:
            # Two logins at one address in different letter case share one identity;
            # changing the identity's password from either would hand the other
            # row's memberships to whoever knows this one. Support resolves it.
            raise HTTPException(
                status_code=409,
                detail="This email has more than one login; contact support@pivota.cc to merge them.",
            )
        user = rows[0]
        
        # Verify current password
        # Counted under the account, with a limit of its own.
        async def lookup():
            return user["password_hash"], True

        try:
            right = await signin_attempt_limit.check_password(
                signin_attempt_limit.PASSWORD_SET, account=_normalize_email(user["email"]),
                address=address, password=data.current_password, lookup=lookup)
        except signin_attempt_limit.TooManyAttempts:
            raise too_many()
        except Exception as exc:
            logger.warning("[Auth] change-password refused: error_type=%s", type(exc).__name__)
            raise unavailable()
        if not right:
            raise HTTPException(status_code=400, detail="Current password is incorrect")
        
        # Hash new password
        new_password_hash = await hash_in_thread(data.new_password)
        
        # Update password
        await database.execute(
            "UPDATE users SET password_hash = :password_hash WHERE id = :id",
            {"password_hash": new_password_hash, "id": user["id"]}
        )
        identity_id = current_user.get("identity_id")
        if not identity_id:
            identity = await _safe_ensure_identity(
                email=current_user["email"],
                full_name=current_user.get("full_name"),
            )
            identity_id = identity.get("identity_id") if identity else None
        if identity_id:
            await _safe_upsert_credential_hash(
                identity_id=identity_id,
                password_hash=new_password_hash,
                source="change_password",
            )

        employee_identity = await _fetch_active_employee_identity(current_user["email"])
        if employee_identity and _caller_is_the_employee(current_user, dict(user), employee_identity):
            legacy_password_hash = hashlib.sha256(
                f"{data.new_password}pivota_employee_salt_v1".encode()
            ).hexdigest()
            try:
                await database.execute(
                    "UPDATE employees SET password = :password WHERE LOWER(email) = LOWER(:email)",
                    {"password": legacy_password_hash, "email": current_user["email"]},
                )
            except Exception as exc:
                logger.warning("[Auth] Failed to sync employee legacy password: %s", exc)
        elif employee_identity:
            await _safe_record_identity_event(
                event_type="employee_password_sync_refused",
                email=_normalize_email(current_user["email"]),
                details={
                    "membership_type": str(current_user.get("membership_type") or ""),
                    "users_role": str(dict(user).get("role") or ""),
                    "employee_id": str(employee_identity.get("employee_id") or ""),
                    "source": "change_password",
                },
            )
        
        return MessageResponse(
            success=True,
            message="Password changed successfully"
        )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to change password: {str(e)}"
        )


def _caller_is_the_employee(current_user: dict, user: dict, employee: dict) -> bool:
    """Whether a change-password caller may also rewrite the employee's legacy password.

    The legacy employees.password is the only proof login accepts for promoting a
    non-staff users row to staff, so only the employee may set it here: a token
    issued for an employee membership (for this employee, when it names one), or a
    legacy token with no membership_type whose users row is itself staff. A merchant
    or agent token at the same address changes that account's own password only.
    Reset-password keeps syncing: it proves the mailbox.
    """
    membership_type = str(current_user.get("membership_type") or "").strip().lower()
    if membership_type == "employee":
        claimed = str(current_user.get("employee_id") or "").strip()
        return not claimed or claimed == str(employee.get("employee_id") or "")
    if membership_type:
        return False
    return not _is_non_staff_account_role(user.get("role")) and bool(str(user.get("role") or "").strip())


@router.post("/forgot-password", response_model=MessageResponse)
async def forgot_password(data: ForgotPasswordRequest):
    """
    Request password reset
    Generates a reset token and stores it in database
    """
    try:
        normalized_email = _normalize_email(data.email)
        import secrets
        from datetime import timedelta
        
        # Check if user exists
        # Some deployments use `id` instead of `user_id`, but for this flow
        # we only need to know whether an email exists, so select email only
        user = _record_to_dict(await database.fetch_one(
            "SELECT email, role FROM users WHERE LOWER(email) = LOWER(:email) LIMIT 1",
            {"email": normalized_email},
        ))
        employee_identity = await _fetch_active_employee_identity(normalized_email)

        # Always return the same response so callers can't enumerate which
        # emails / portals exist.
        generic_response = MessageResponse(
            success=True,
            message="If the email exists, a password reset link has been sent",
        )

        # Membership guardrail: when the caller tells us which portal they're
        # resetting from, only proceed if the account actually has an active
        # membership for THAT portal. This stops reset links (and the merchant
        # backfill below) from being issued for a portal the account doesn't
        # belong to.
        if data.portal and not await _email_has_portal_membership(
            data.portal, normalized_email, user, employee_identity
        ):
            await _safe_record_identity_event(
                event_type="password_reset_denied",
                email=normalized_email,
                details={"portal": data.portal, "reason": "no_active_membership"},
            )
            return generic_response

        if not user:
            # Backfill a login user for a known employee so the reset has a row
            # to write. Scoped to employee resets (or legacy portal-less calls).
            if employee_identity and data.portal in (None, "employee"):
                try:
                    await _sync_employee_auth_user(
                        employee=employee_identity,
                        plain_password=secrets.token_urlsafe(12),
                    )
                    user = {
                        "email": normalized_email,
                        "role": employee_identity["role"],
                    }
                except Exception as exc:
                    logger.warning("[Auth] Failed to backfill employee user for reset: %s", exc)

            # Merchant bootstrap: a known merchant-onboarding contact with no
            # users row yet. Restricted to an explicit merchant-portal reset, so
            # forgot-password can no longer silently mint merchant accounts for
            # other (or unspecified) portals.
            if not user and data.portal == "merchant":
                merchant = await database.fetch_one(
                    """
                    SELECT merchant_id, business_name FROM merchant_onboarding
                    WHERE LOWER(contact_email) = LOWER(:email)
                      AND COALESCE(status, '') != 'deleted'
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    {"email": normalized_email},
                )
                if merchant:
                    from utils.auth import hash_password

                    password_hash = hash_password(secrets.token_urlsafe(12))
                    await database.execute(
                        """
                        INSERT INTO users (email, password_hash, full_name, role, active, merchant_id)
                        VALUES (:email, :password_hash, :full_name, :role, :active, :merchant_id)
                        """,
                        {
                            "email": normalized_email,
                            "password_hash": password_hash,
                            "full_name": merchant["business_name"] or normalized_email.split("@")[0],
                            "role": "merchant",
                            "active": True,
                            "merchant_id": merchant["merchant_id"],
                        },
                    )
                    logger.info(
                        "[Auth] Auto-created merchant user for %s to support password reset",
                        normalized_email,
                    )
                    user = {
                        "email": normalized_email,
                        "role": "merchant",
                    }

            # Agent bootstrap: an agent owner_email with no users row yet (staff
            # create agents that way). Same shape as the merchant bootstrap: a
            # random password only the mailbox can replace, and an explicit
            # agent-portal reset only. Redeeming the link links the agent
            # (_link_tenants_after_mailbox_proof); self-registration of the
            # address is refused, so this is how such an owner gets in.
            if not user and data.portal == "agent":
                agent_id = await _resolve_agent_id_for_email(normalized_email)
                if agent_id:
                    from utils.auth import hash_password

                    await database.execute(
                        """
                        INSERT INTO users (email, password_hash, full_name, role, active)
                        VALUES (:email, :password_hash, :full_name, :role, :active)
                        """,
                        {
                            "email": normalized_email,
                            "password_hash": hash_password(secrets.token_urlsafe(12)),
                            "full_name": normalized_email.split("@")[0],
                            "role": "agent",
                            "active": True,
                        },
                    )
                    logger.info(
                        "[Auth] Auto-created agent user for %s to support password reset",
                        normalized_email,
                    )
                    user = {"email": normalized_email, "role": "agent"}

            if not user:
                # Don't reveal if email exists or not (security best practice)
                return generic_response

        # Generate reset token (valid for 1 hour)
        reset_token = secrets.token_urlsafe(32)
        expires_at = datetime.utcnow() + timedelta(hours=1)
        
        # Store reset token in database, remembering which portal minted it.
        await _ensure_password_reset_tokens_table()
        await database.execute(
            """
            INSERT INTO password_reset_tokens (token, user_email, portal, expires_at)
            VALUES (:token, :email, :portal, :expires_at)
            """,
            {
                "token": reset_token,
                "email": normalized_email,
                "portal": data.portal,
                "expires_at": expires_at,
            },
        )
        
        # Build reset link. Prefer the portal the request actually came from;
        # only fall back to inferring it from the user's role for legacy callers
        # that don't send a portal. Role alone is wrong for dual-role accounts
        # (e.g. an employee who also has a merchant users row), which would
        # otherwise be routed to the merchant portal regardless of where they
        # asked to reset from.
        base_url = _portal_reset_base_url(data.portal)
        if not base_url:
            base_url = getattr(settings, "merchant_portal_base_url", "https://merchant.pivota.cc")
            try:
                role = user["role"] if user else None
            except Exception:
                role = None
            if role in {"super_admin", "admin", "employee", "outsourced"}:
                base_url = getattr(settings, "employee_portal_base_url", "https://employee.pivota.cc")
            elif role == "agent":
                base_url = getattr(settings, "agent_portal_base_url", "https://developer.pivota.cc")
        base_url = base_url.rstrip("/")

        reset_link = f"{base_url}/reset-password?token={reset_token}"

        # Best-effort email delivery; failures are logged only
        _send_reset_password_email(normalized_email, reset_link)
        
        return MessageResponse(
            success=True,
            message="If the email exists, a password reset link has been sent"
        )
        
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process password reset: {str(e)}"
        )


async def _link_tenants_after_mailbox_proof(email: str, portal: Optional[str]) -> None:
    """Record the tenant links an email match suggests, now that the mailbox is proven.

    A redeemed reset token was emailed to this address, so whoever redeemed it reads
    the mailbox. That is the proof login no longer infers from an email match:
    - merchant (or portal-less) reset of a role=merchant users row with no
      merchant_id: link the latest non-deleted onboarding whose contact_email is
      this address;
    - agent (or portal-less) reset of a role=agent users row: record an active
      agent membership for every agent whose owner_email is this address.
    Best effort: a failure here leaves the password reset in place.
    """
    try:
        user = _record_to_dict(await database.fetch_one(
            "SELECT email, role, merchant_id FROM users WHERE LOWER(email) = LOWER(:email) LIMIT 1",
            {"email": email},
        ))
        role = ((user or {}).get("role") or "").strip().lower()
        if not user:
            return
        if role == "merchant" and portal in (None, "merchant") and not user.get("merchant_id"):
            merchant = await database.fetch_one(
                """
                SELECT merchant_id FROM merchant_onboarding
                WHERE LOWER(contact_email) = LOWER(:email)
                  AND COALESCE(status, '') != 'deleted'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                {"email": email},
            )
            if merchant and merchant["merchant_id"]:
                await database.execute(
                    """
                    UPDATE users SET merchant_id = :merchant_id
                    WHERE LOWER(email) = LOWER(:email) AND merchant_id IS NULL
                    """,
                    {"merchant_id": str(merchant["merchant_id"]), "email": email},
                )
        elif role == "agent" and portal in (None, "agent"):
            rows = await database.fetch_all(
                "SELECT agent_id, agent_name FROM agents WHERE LOWER(COALESCE(owner_email, '')) = LOWER(:email)",
                {"email": email},
            )
            for row in rows or []:
                agent = dict(row)
                if not agent.get("agent_id"):
                    continue
                await _safe_upsert_membership(
                    email=_normalize_email(email),
                    membership_type="agent",
                    role="agent",
                    entity_id=str(agent["agent_id"]),
                    status="active",
                    full_name=agent.get("agent_name"),
                    source="password_reset_mailbox_proof",
                )
    except Exception as exc:
        logger.warning("[Auth] Post-reset tenant link skipped: %s", type(exc).__name__)


@router.post("/reset-password", response_model=MessageResponse)
async def reset_password(data: ResetPasswordRequest):
    """
    Reset password using token from forgot-password flow
    """
    try:
        await _ensure_password_reset_tokens_table()
        # Verify token exists and is valid
        token_record = await database.fetch_one(
            """
            SELECT token, user_email, portal, expires_at, used
            FROM password_reset_tokens
            WHERE token = :token
            """,
            {"token": data.token}
        )

        if not token_record:
            raise HTTPException(status_code=400, detail="Invalid or expired reset token")

        if token_record["used"]:
            raise HTTPException(status_code=400, detail="Reset token has already been used")

        if datetime.utcnow() > token_record["expires_at"]:
            raise HTTPException(status_code=400, detail="Reset token has expired")

        # Membership guardrail: a token minted for a specific portal may only be
        # redeemed while the account still holds an active membership for it.
        token_portal = (token_record["portal"] or "").strip().lower() or None
        if token_portal:
            token_user = _record_to_dict(await database.fetch_one(
                "SELECT email, role FROM users WHERE LOWER(email) = LOWER(:email) LIMIT 1",
                {"email": token_record["user_email"]},
            ))
            token_employee = await _fetch_active_employee_identity(token_record["user_email"])
            if not await _email_has_portal_membership(
                token_portal, token_record["user_email"], token_user, token_employee
            ):
                raise HTTPException(
                    status_code=403,
                    detail=f"No active {token_portal} membership for this account",
                )

        # Hash new password
        new_password_hash = await hash_in_thread(data.new_password)
        
        # Update user password
        # Every row at this address, in any case: the link went to this mailbox, so
        # whoever redeemed it owns the address, and a squatter's case-variant row
        # must not keep a password they chose.
        await database.execute(
            "UPDATE users SET password_hash = :password_hash WHERE LOWER(email) = LOWER(:email)",
            {"password_hash": new_password_hash, "email": token_record["user_email"]}
        )
        identity = await _safe_ensure_identity(
            email=token_record["user_email"],
        )
        if identity:
            await _safe_upsert_credential_hash(
                identity_id=identity["identity_id"],
                password_hash=new_password_hash,
                source="reset_password",
            )

        employee_identity = await _fetch_active_employee_identity(token_record["user_email"])
        if employee_identity:
            legacy_password_hash = hashlib.sha256(
                f"{data.new_password}pivota_employee_salt_v1".encode()
            ).hexdigest()
            try:
                await database.execute(
                    "UPDATE employees SET password = :password WHERE LOWER(email) = LOWER(:email)",
                    {"password": legacy_password_hash, "email": token_record["user_email"]},
                )
            except Exception as exc:
                logger.warning("[Auth] Failed to sync employee legacy reset password: %s", exc)
        
        # Mark token as used
        await database.execute(
            "UPDATE password_reset_tokens SET used = TRUE WHERE token = :token",
            {"token": data.token}
        )

        # The token is used: earlier failures stop counting against this account.
        await signin_attempt_limit.clear_account(_normalize_email(token_record["user_email"]))

        await _link_tenants_after_mailbox_proof(token_record["user_email"], token_portal)
        
        return MessageResponse(
            success=True,
            message="Password reset successfully. You can now login with your new password."
        )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to reset password: {str(e)}"
        )
