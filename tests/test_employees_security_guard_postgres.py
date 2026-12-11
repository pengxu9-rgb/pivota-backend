"""The employee change guard (routes/employees_security.py _guard_change) against REAL Postgres.

The portal hides these controls, but a request sent around the portal reaches the API directly: an admin could
make themselves super admin, change their own row, or remove the last super admin. These tests call the handlers
with a token payload, as get_current_user returns it, on a throwaway database.

    DATABASE_URL=postgresql://postgres@localhost:5432/<name with _test or dialect_check> \\
        python -m pytest tests/test_employees_security_guard_postgres.py
"""

from __future__ import annotations

import asyncio
import contextvars
import os

import pytest
from fastapi import HTTPException

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")

pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL (see the module docstring)")

_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_")

_EMPLOYEES = """
CREATE TABLE employees (
    employee_id VARCHAR(50) PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    email VARCHAR(100) UNIQUE NOT NULL,
    password VARCHAR(255),
    role VARCHAR(50) NOT NULL,
    department VARCHAR(100),
    status VARCHAR(20) DEFAULT 'active',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    last_login TIMESTAMP WITH TIME ZONE
)
"""


def _assert_throwaway_database() -> None:
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop employees in {dbname!r}")


@pytest.fixture(autouse=True)
async def db():
    from db.database import database

    _assert_throwaway_database()
    was = database.is_connected
    if not was:
        await database.connect()
    await database.execute("DROP TABLE IF EXISTS employees")
    await database.execute(_EMPLOYEES)
    yield database
    await database.execute("DROP TABLE IF EXISTS employees")
    if not was and database.is_connected:
        await database.disconnect()


async def _person(db, employee_id, email, role, status="active"):
    await db.execute(
        "INSERT INTO employees (employee_id, name, email, role, status) VALUES (:i, :n, :e, :r, :s)",
        {"i": employee_id, "n": f"Person {employee_id}", "e": email, "r": role, "s": status},
    )


async def _row(db, employee_id):
    return dict(await db.fetch_one("SELECT role, status FROM employees WHERE employee_id = :i", {"i": employee_id}))


def _me(role, email="me@example.test"):
    """A token payload as get_current_user returns it. The guard trusts the caller's ROW, not this role."""
    return {"sub": "u1", "email": email, "role": role}


async def _caller(db, role, email="me@example.test", status="active"):
    await _person(db, f"emp_caller_{role}", email, role, status)


async def _refused(call, code):
    with pytest.raises(HTTPException) as raised:
        await call
    assert raised.value.status_code == code, raised.value.detail
    return raised.value.detail


async def test_your_own_row_is_refused_whatever_the_case_or_spaces(db):
    from routes import employees_security as es

    await _person(db, "emp_me", " Me@Example.test ", "admin")
    await _person(db, "emp_s", "sky@example.test", "super_admin")
    await _refused(es.update_employee("emp_me", role="super_admin", current_user=_me("admin")), 403)
    await _refused(es.update_employee("emp_me", name="New name", current_user=_me("admin")), 403)
    await _refused(es.delete_employee("emp_me", current_user=_me("admin")), 403)
    assert await _row(db, "emp_me") == {"role": "admin", "status": "active"}


async def test_a_token_without_an_email_changes_nothing(db):
    from routes import employees_security as es

    await _caller(db, "admin")
    await _person(db, "emp_a", "avery@example.test", "employee")
    await _refused(es.update_employee("emp_a", role="outsourced", current_user=_me("admin", email="  ")), 403)
    assert await _row(db, "emp_a") == {"role": "employee", "status": "active"}


async def test_an_admin_cannot_grant_super_admin_or_touch_a_super_admin(db):
    from routes import employees_security as es

    await _caller(db, "admin")
    await _person(db, "emp_a", "avery@example.test", "employee")
    await _person(db, "emp_s", "sky@example.test", "super_admin")
    await _person(db, "emp_t", "tal@example.test", "super_admin")
    await _refused(es.update_employee("emp_a", role="super_admin", current_user=_me("admin")), 403)
    await _refused(es.update_employee("emp_s", role="employee", current_user=_me("admin")), 403)
    await _refused(es.update_employee("emp_s", name="Renamed", current_user=_me("admin")), 403)
    await _refused(es.delete_employee("emp_s", current_user=_me("admin")), 403)
    request = es.CreateEmployeeRequest(name="New Super", email="new@example.test", role="super_admin")
    await _refused(es.create_employee(request, current_user=_me("admin")), 403)
    assert await _row(db, "emp_a") == {"role": "employee", "status": "active"}
    assert await _row(db, "emp_s") == {"role": "super_admin", "status": "active"}
    assert (await db.fetch_one("SELECT COUNT(*) AS n FROM employees WHERE email = 'new@example.test'"))["n"] == 0


async def test_an_admin_still_changes_an_ordinary_employee(db):
    from routes import employees_security as es

    await _caller(db, "admin")
    await _person(db, "emp_a", "avery@example.test", "employee")
    assert (await es.update_employee("emp_a", role="outsourced", current_user=_me("admin")))["status"] == "success"
    assert (await es.delete_employee("emp_a", current_user=_me("admin")))["status"] == "success"
    assert await _row(db, "emp_a") == {"role": "outsourced", "status": "inactive"}


async def test_the_last_active_super_admin_is_never_demoted_or_deactivated(db, monkeypatch):
    """A backstop: a super admin changing another needs their own active super admin row, so two are always active
    when this is checked today. The caller's row is stood in for here so the rule itself is tested."""
    from routes import employees_security as es

    async def a_super_with_no_row(current_user):
        return "super_admin"

    monkeypatch.setattr(es, "_caller_role", a_super_with_no_row)
    await _person(db, "emp_s", "sky@example.test", "super_admin")
    await _person(db, "emp_t", "tal@example.test", "super_admin", status="inactive")
    me = _me("super_admin")
    assert "last active super admin" in await _refused(es.update_employee("emp_s", role="admin", current_user=me), 409)
    await _refused(es.update_employee("emp_s", status="inactive", current_user=me), 409)
    await _refused(es.delete_employee("emp_s", current_user=me), 409)
    assert await _row(db, "emp_s") == {"role": "super_admin", "status": "active"}
    # Renaming the last one, or reactivating another, is fine.
    assert (await es.update_employee("emp_s", name="Sky", current_user=me))["status"] == "success"
    assert (await es.update_employee("emp_t", status="active", current_user=me))["status"] == "success"


async def test_a_super_admin_may_demote_another_and_keeps_their_own_row(db):
    from routes import employees_security as es

    await _person(db, "emp_s", "sky@example.test", "super_admin")
    await _person(db, "emp_t", "tal@example.test", "super_admin")
    assert (await es.update_employee("emp_t", role="admin", current_user=_me("super_admin", "sky@example.test")))[
        "status"] == "success"
    await _refused(es.update_employee("emp_s", role="admin", current_user=_me("super_admin", "sky@example.test")), 403)
    # Tal, demoted, still holds a super admin token: their row now says admin.
    await _refused(es.update_employee("emp_s", role="admin", current_user=_me("super_admin", "tal@example.test")), 403)


async def test_the_callers_row_not_their_token_decides(db):
    """Review 1: a token outlives a demotion or deactivation; the guard reads the caller's row under the lock."""
    from routes import employees_security as es

    await _person(db, "emp_s", "sky@example.test", "super_admin")
    await _person(db, "emp_a", "avery@example.test", "employee")
    await _person(db, "emp_d", "dee@example.test", "admin")
    await _person(db, "emp_x", "gone@example.test", "super_admin", status="inactive")
    # The token says super admin, the row says admin: no change to a super admin, no super admin grant.
    as_dee = _me("super_admin", "dee@example.test")
    await _refused(es.update_employee("emp_s", role="employee", current_user=as_dee), 403)
    await _refused(es.update_employee("emp_a", role="super_admin", current_user=as_dee), 403)
    await _refused(es.create_employee(es.CreateEmployeeRequest(name="N", email="n@example.test", role="super_admin"),
                                      current_user=as_dee), 403)
    # A deactivated row, or no row at all, changes nothing, even an ordinary employee.
    await _refused(es.update_employee("emp_a", role="outsourced", current_user=_me("super_admin", "gone@example.test")), 403)
    await _refused(es.delete_employee("emp_a", current_user=_me("admin", "nobody@example.test")), 403)
    await _refused(es.create_employee(es.CreateEmployeeRequest(name="N", email="n@example.test", role="employee"),
                                      current_user=_me("admin", "nobody@example.test")), 403)
    assert await _row(db, "emp_s") == {"role": "super_admin", "status": "active"}
    assert await _row(db, "emp_a") == {"role": "employee", "status": "active"}
    assert (await db.fetch_one("SELECT COUNT(*) AS n FROM employees WHERE email = 'n@example.test'"))["n"] == 0


async def test_two_super_admins_demoting_each_other_at_once_leave_one(db):
    """Served under one lock: without it each reads the other's row before either commits, both still super admins,
    and both demotions land, leaving none."""
    from routes import employees_security as es

    await _person(db, "emp_s", "sky@example.test", "super_admin")
    await _person(db, "emp_t", "tal@example.test", "super_admin")
    # Each call in a fresh context, as each request is served: a copied context would share one connection.
    calls = (es.update_employee("emp_t", role="admin", current_user=_me("super_admin", "sky@example.test")),
             es.update_employee("emp_s", role="admin", current_user=_me("super_admin", "tal@example.test")))
    tasks = [asyncio.create_task(call, context=contextvars.Context()) for call in calls]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    # Served in turn: the second finds its own row already demoted by the first, so it is refused.
    refused = [r for r in results if isinstance(r, HTTPException)]
    assert len(refused) == 1 and refused[0].status_code == 403, results
    n = await db.fetch_one("SELECT COUNT(*) AS n FROM employees WHERE role = 'super_admin' AND status = 'active'")
    assert n["n"] == 1


async def test_a_null_status_is_active_and_a_role_is_read_as_sign_in_reads_it(db):
    """Review 2: sign-in takes a NULL status as active and trims and lowercases the role; so does the guard, or a
    real admin could sign in and be refused every change, and a NULL-status super admin would not be counted."""
    from routes import employees_security as es

    await _person(db, "emp_me", "me@example.test", " Super_Admin ")
    await db.execute("UPDATE employees SET status = NULL WHERE employee_id = 'emp_me'")
    await _person(db, "emp_s", "sky@example.test", "super_admin")
    await db.execute("UPDATE employees SET status = NULL WHERE employee_id = 'emp_s'")
    await _person(db, "emp_a", "avery@example.test", "employee")
    me = _me("super_admin")
    assert (await es.update_employee("emp_a", role="outsourced", current_user=me))["status"] == "success"
    # Sky (NULL status) counts as active, so with the caller there are two and Sky may be demoted.
    assert (await es.update_employee("emp_s", role="admin", current_user=me))["status"] == "success"


async def test_two_rows_with_the_callers_email_are_refused(db):
    from routes import employees_security as es

    await _person(db, "emp_me", "me@example.test", "admin")
    await _person(db, "emp_me2", "ME@example.test", "admin")
    await _person(db, "emp_a", "avery@example.test", "employee")
    await _refused(es.update_employee("emp_a", role="outsourced", current_user=_me("admin")), 403)


async def test_a_missing_employee_is_404_and_changes_nothing(db):
    from routes import employees_security as es

    await _caller(db, "admin")
    await _refused(es.update_employee("emp_none", role="employee", current_user=_me("admin")), 404)
    await _refused(es.delete_employee("emp_none", current_user=_me("admin")), 404)
