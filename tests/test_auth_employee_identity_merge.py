import hashlib

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import auth as auth_module
from utils.auth import decode_token, hash_password
from signin_attempts_uncounted import signin_attempts_uncounted  # noqa: F401

pytestmark = pytest.mark.usefixtures("signin_attempts_uncounted")


def _client():
    app = FastAPI()
    app.include_router(auth_module.router)
    return TestClient(app)


def test_api_auth_login_does_not_promote_a_merchant_row_with_the_merchant_password(monkeypatch):
    """A merchant password is not an employee password.

    This test used to assert the opposite: an employees row with no password
    of its own, plus a merchant users row at the same address, and the MERCHANT
    password came back as an admin token, with the users row rewritten to
    role=admin. A merchant can move its login email onto an unclaimed address
    without proving the mailbox, so that was a merchant -> staff escalation.
    The login now authenticates the account whose password it verified.
    """
    password = "Admin123!"
    user_record = {
        "id": 44,
        "email": "employee@example.com",
        "password_hash": hash_password(password),
        "full_name": "Public Owner",
        "role": "merchant",
        "active": True,
        "merchant_id": "merch_old",
    }
    employee_record = {
        "employee_id": "emp_owner",
        "name": "Owner Example",
        "email": "employee@example.com",
        "password": None,
        "role": "admin",
        "status": "active",
        "permissions": '["reviews.read"]',
    }
    executed = []

    async def fake_fetch_one(*args, **kwargs):
        query = str(kwargs.get("query") or (args[0] if args else ""))
        if "FROM employees" in query:
            return employee_record
        if "FROM users" in query:
            return user_record
        return None

    async def fake_execute(*args, **kwargs):
        query = str(kwargs.get("query") or (args[0] if args else ""))
        values = kwargs.get("values")
        if values is None and len(args) > 1:
            values = args[1]
        executed.append((query, values))
        return None

    memberships = []

    async def fake_upsert_membership(**kwargs):
        memberships.append(kwargs)
        return None

    async def no_membership(email, membership_type):
        return None

    monkeypatch.setattr(auth_module.database, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(auth_module.database, "execute", fake_execute)
    monkeypatch.setattr(auth_module, "_safe_upsert_membership", fake_upsert_membership)
    monkeypatch.setattr(auth_module, "_safe_get_active_membership", no_membership)

    res = _client().post(
        "/api/auth/login",
        json={"email": " employee@example.com ", "password": password},
    )

    assert res.status_code == 200
    payload = res.json()
    assert payload["success"] is True
    assert payload["user"]["email"] == "employee@example.com"
    assert payload["user"]["role"] == "merchant"
    assert payload["user"]["merchant_id"] == "merch_old"
    assert "employee_id" not in payload["user"]

    token_payload = decode_token(payload["token"])
    assert token_payload["role"] == "merchant"
    assert "employee_id" not in token_payload

    # The users row was not rewritten to staff, and no employee membership was
    # seeded with the merchant's password hash.
    assert not any("UPDATE users" in query and ":role" in query for query, _ in executed)
    assert not any("INSERT INTO users" in query for query, _ in executed)
    assert not any(m.get("membership_type") == "employee" for m in memberships)

    # Portal-scoped: the employee portal is refused outright.
    res = _client().post(
        "/api/auth/login",
        json={"email": "employee@example.com", "password": password, "portal": "employee"},
    )
    assert res.status_code == 403


def test_api_auth_login_employee_password_still_reclaims_a_merchant_row(monkeypatch):
    """The employee's own (legacy employees.password) password is proof: the
    row is promoted and its password replaced by the employee's."""
    merchant_password = "Merchant123!"
    employee_password = "Employee123!"
    user_record = {
        "id": 44,
        "email": "employee@example.com",
        "password_hash": hash_password(merchant_password),
        "full_name": "Public Owner",
        "role": "merchant",
        "active": True,
        "merchant_id": "merch_old",
    }
    employee_record = {
        "employee_id": "emp_owner",
        "name": "Owner Example",
        "email": "employee@example.com",
        "password": hashlib.sha256(f"{employee_password}pivota_employee_salt_v1".encode()).hexdigest(),
        "role": "admin",
        "status": "active",
        "permissions": [],
    }
    executed = []

    async def fake_fetch_one(*args, **kwargs):
        query = str(kwargs.get("query") or (args[0] if args else ""))
        if "FROM employees" in query:
            return employee_record
        if "FROM users" in query:
            return user_record
        return None

    async def fake_execute(*args, **kwargs):
        query = str(kwargs.get("query") or (args[0] if args else ""))
        values = kwargs.get("values")
        if values is None and len(args) > 1:
            values = args[1]
        executed.append((query, values))
        return None

    async def no_membership(email, membership_type):
        return None

    monkeypatch.setattr(auth_module.database, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(auth_module.database, "execute", fake_execute)
    monkeypatch.setattr(auth_module, "_safe_get_active_membership", no_membership)

    res = _client().post(
        "/api/auth/login",
        json={"email": "employee@example.com", "password": employee_password},
    )

    assert res.status_code == 200
    payload = res.json()
    assert payload["user"]["role"] == "admin"
    assert payload["user"]["employee_id"] == "emp_owner"

    upserts = [values for query, values in executed if "INSERT INTO users" in query]
    assert upserts and upserts[0]["role"] == "admin"
    assert upserts[0]["password_hash"].startswith("$2")
    assert auth_module.verify_password(employee_password, upserts[0]["password_hash"])


def test_api_auth_login_employee_portal_uses_scoped_employee_membership(monkeypatch):
    """The employee's own legacy password is proven, so the scoped employee membership
    (not the merchant row) is what the token carries. Without that proof the same
    login is refused: see the test below."""
    password = "Admin123!"
    user_record = {
        "id": 44,
        "email": "employee@example.com",
        "password_hash": hash_password(password),
        "full_name": "Public Owner",
        "role": "merchant",
        "active": True,
        "merchant_id": "merch_old",
    }
    employee_record = {
        "employee_id": "emp_owner",
        "name": "Owner Example",
        "email": "employee@example.com",
        "password": hashlib.sha256(f"{password}pivota_employee_salt_v1".encode()).hexdigest(),
        "role": "admin",
        "status": "active",
        "permissions": ["reviews.read"],
    }
    employee_membership = {
        "membership_id": "membership_emp_owner",
        "identity_id": "identity_owner",
        "membership_type": "employee",
        "role": "admin",
        "status": "active",
        "entity_id": "emp_owner",
        "permissions": ["reviews.read"],
        "identity": {
            "identity_id": "identity_owner",
            "email": "employee@example.com",
            "email_normalized": "employee@example.com",
            "full_name": "Owner Example",
            "status": "active",
        },
    }

    async def fake_fetch_one(*args, **kwargs):
        query = str(kwargs.get("query") or (args[0] if args else ""))
        if "FROM employees" in query:
            return employee_record
        if "FROM users" in query:
            return user_record
        return None

    async def fake_execute(*args, **kwargs):
        return None

    async def fake_get_active_membership(email, membership_type):
        if email == "employee@example.com" and membership_type == "employee":
            return employee_membership
        return None

    monkeypatch.setattr(auth_module.database, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(auth_module.database, "execute", fake_execute)
    monkeypatch.setattr(auth_module, "_safe_get_active_membership", fake_get_active_membership)

    res = _client().post(
        "/api/auth/login",
        json={"email": "employee@example.com", "password": password, "portal": "employee"},
    )

    assert res.status_code == 200
    payload = res.json()
    assert payload["user"]["id"] == "identity_owner"
    assert payload["user"]["membership_type"] == "employee"
    assert payload["user"]["employee_id"] == "emp_owner"
    assert "merchant_id" not in payload["user"]

    token_payload = decode_token(payload["token"])
    assert token_payload["sub"] == "identity_owner"
    assert token_payload["aud"] == "employee-portal"
    assert token_payload["membership_type"] == "employee"
    assert token_payload["membership_id"] == "membership_emp_owner"
    assert token_payload["employee_id"] == "emp_owner"
    assert "merchant_id" not in token_payload


def test_api_auth_login_employee_portal_refuses_a_merchant_row_on_the_membership_alone(monkeypatch):
    """A merchant users row whose password verified, at an address with an active
    employees row (no password of its own) and an active employee membership: the
    membership alone is no proof. Backfills and employees_create write one with no
    users row at the address, and a public sign-up could then create that row, so the
    employee portal refuses and no employee claim is issued on any portal."""
    password = "Merchant123!"
    addr = "staff-a" + chr(64) + "example.com"
    user_record = {
        "id": 45,
        "email": addr,
        "password_hash": hash_password(password),
        "full_name": "Shop A",
        "role": "merchant",
        "active": True,
        "merchant_id": None,
    }
    employee_record = {
        "employee_id": "emp_a",
        "name": "Staff A",
        "email": addr,
        "password": None,
        "role": "admin",
        "status": "active",
        "permissions": [],
    }
    employee_membership = {
        "membership_id": "membership_emp_a",
        "identity_id": "identity_a",
        "membership_type": "employee",
        "role": "admin",
        "status": "active",
        "entity_id": "emp_a",
        "permissions": [],
        "identity": {"identity_id": "identity_a", "email": addr, "email_normalized": addr,
                     "full_name": "Staff A", "status": "active"},
    }
    writes = []

    async def fake_fetch_one(*args, **kwargs):
        query = str(kwargs.get("query") or (args[0] if args else ""))
        if "FROM employees" in query:
            return employee_record
        if "FROM users" in query:
            return user_record
        return None

    async def fake_execute(*args, **kwargs):
        writes.append(str(kwargs.get("query") or (args[0] if args else "")))
        return None

    async def fake_get_active_membership(email, membership_type):
        return employee_membership if membership_type == "employee" else None

    monkeypatch.setattr(auth_module.database, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(auth_module.database, "execute", fake_execute)
    monkeypatch.setattr(auth_module, "_safe_get_active_membership", fake_get_active_membership)

    res = _client().post("/api/auth/login", json={"email": addr, "password": password, "portal": "employee"})
    assert res.status_code == 403, res.text

    res = _client().post("/api/auth/login", json={"email": addr, "password": password})
    assert res.status_code != 200 or "employee_id" not in decode_token(res.json()["token"])
    assert not any("UPDATE users" in q and "role = :role" in q for q in writes)


def test_api_auth_login_employee_portal_rejects_customer_or_merchant_only_identity(monkeypatch):
    password = "Admin123!"
    user_record = {
        "id": 44,
        "email": "employee@example.com",
        "password_hash": hash_password(password),
        "full_name": "Public Owner",
        "role": "merchant",
        "active": True,
        "merchant_id": "merch_old",
    }

    async def fake_fetch_one(*args, **kwargs):
        query = str(kwargs.get("query") or (args[0] if args else ""))
        if "FROM employees" in query:
            return None
        if "FROM users" in query:
            return user_record
        return None

    async def fake_execute(*args, **kwargs):
        return None

    async def fake_get_active_membership(email, membership_type):
        return None

    monkeypatch.setattr(auth_module.database, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(auth_module.database, "execute", fake_execute)
    monkeypatch.setattr(auth_module, "_safe_get_active_membership", fake_get_active_membership)

    res = _client().post(
        "/api/auth/login",
        json={"email": "employee@example.com", "password": password, "portal": "employee"},
    )

    assert res.status_code == 403
    assert "No active employee membership" in res.json()["detail"]


def test_api_auth_login_backfills_users_row_for_legacy_employee_only(monkeypatch):
    password = "Admin123!"
    employee_record = {
        "employee_id": "emp_owner",
        "name": "Owner Example",
        "email": "employee@example.com",
        "password": hashlib.sha256(f"{password}pivota_employee_salt_v1".encode()).hexdigest(),
        "role": "employee",
        "status": "active",
        "permissions": [],
    }
    executed = []

    async def fake_fetch_one(*args, **kwargs):
        query = str(kwargs.get("query") or (args[0] if args else ""))
        if "FROM employees" in query:
            return employee_record
        if "FROM users" in query:
            return None
        return None

    async def fake_execute(*args, **kwargs):
        query = str(kwargs.get("query") or (args[0] if args else ""))
        values = kwargs.get("values")
        if values is None and len(args) > 1:
            values = args[1]
        executed.append((query, values))
        return None

    monkeypatch.setattr(auth_module.database, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(auth_module.database, "execute", fake_execute)

    res = _client().post(
        "/api/auth/login",
        json={"email": "employee@example.com", "password": password},
    )

    assert res.status_code == 200
    payload = res.json()
    assert payload["user"]["role"] == "employee"
    assert payload["user"]["employee_id"] == "emp_owner"

    sync_values = [values for query, values in executed if "INSERT INTO users" in query]
    assert sync_values
    assert sync_values[0]["email"] == "employee@example.com"
    assert sync_values[0]["role"] == "employee"
    assert sync_values[0]["password_hash"].startswith("$2")


# --- the comparisons of both lanes, in the file that stubs the counting ------------------------------------------


@pytest.mark.parametrize("password,ok", [("Right1password", True), ("Wrong1password", False), ("", False)])
def test_the_legacy_employee_comparison_accepts_only_the_password(password, ok):
    stored = hashlib.sha256("Right1passwordpivota_employee_salt_v1".encode()).hexdigest()
    assert auth_module._verify_legacy_employee_password(password, {"password": stored}) is ok
    assert auth_module._verify_legacy_employee_password(password, {"password": None}) is False
    assert auth_module._verify_legacy_employee_password(password, None) is False


@pytest.mark.parametrize("path", ["/api/auth/login", "/auth/signin"])
@pytest.mark.parametrize("lane", ["users", "employees"])
@pytest.mark.parametrize("password,ok", [("Right1password", True), ("Wrong1password", False)])
def test_each_lane_signs_in_with_its_password_and_no_other(monkeypatch, path, lane, password, ok):
    from routes import auth_routes

    stored = hashlib.sha256("Right1passwordpivota_employee_salt_v1".encode()).hexdigest()
    hashed = hash_password("Right1password")

    async def one(query, values=None):
        if lane == "employees" and "FROM employees" in query:
            return {"employee_id": "e1", "name": "E", "email": "e@example.com", "password": stored, "role": "employee",
                    "status": "active", "permissions": None}
        if lane == "users" and "FROM users" in query:
            return {"id": 1, "email": "e@example.com", "password_hash": hashed, "full_name": "U", "role": "merchant",
                    "active": True, "merchant_id": "m1", "created_at": None}
        return None

    async def none(*_a, **_k):
        return None

    class Db:
        fetch_one = staticmethod(one)

    monkeypatch.setattr(auth_module, "_auth_fetch_one", one)
    monkeypatch.setattr(auth_routes, "database", Db)
    for name in ("_ensure_auth_database_ready", "_auth_execute", "_safe_verify_identity_password", "_safe_upsert_membership",
                 "_safe_get_active_membership", "_sync_employee_auth_user", "_safe_record_identity_event"):
        monkeypatch.setattr(auth_module, name, none)
    app = FastAPI()
    app.include_router(auth_module.router)
    app.include_router(auth_routes.router)
    resp = TestClient(app).post(path, json={"email": "e@example.com", "password": password})
    assert resp.status_code == (200 if ok else 401), resp.text
