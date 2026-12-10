from fastapi import FastAPI
from fastapi.testclient import TestClient

from contextlib import asynccontextmanager

from routes import employees_security as employees_security_module


@asynccontextmanager
async def _no_transaction():
    yield


async def fake_fetch_all(query, values=None):
    # The change guard reads the caller's own employee row (the test token's email).
    return [{"role": "admin", "status": "active"}] if "FROM employees" in str(query) else []


def test_update_employee_syncs_users_table(monkeypatch):
    app = FastAPI()
    app.include_router(employees_security_module.router)
    client = TestClient(app)

    calls = []

    async def fake_execute(query, values=None):
        calls.append((str(query), values or {}))
        return None

    async def fake_fetch_one(query, values=None):
        if "FOR UPDATE" in str(query):  # the change guard's read of the row being changed
            return {"employee_id": "emp_test", "email": "employee@example.com", "role": "employee", "status": "active"}
        if "SELECT email FROM employees" in str(query):
            return {"email": "employee@example.com"}
        return None

    monkeypatch.setattr(employees_security_module.database, "execute", fake_execute)
    monkeypatch.setattr(employees_security_module.database, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(employees_security_module.database, "transaction", _no_transaction)
    monkeypatch.setattr(employees_security_module.database, "fetch_all", fake_fetch_all)

    res = client.put(
        "/employees/emp_test?name=Owner&role=admin&status=inactive",
        headers={"Authorization": "Bearer test-token"},
    )

    assert res.status_code == 200
    assert any(
        "UPDATE users SET" in query and values.get("active") is False
        for query, values in calls
    )


def test_delete_employee_deactivates_users_table(monkeypatch):
    app = FastAPI()
    app.include_router(employees_security_module.router)
    client = TestClient(app)

    calls = []

    async def fake_execute(query, values=None):
        calls.append((str(query), values or {}))
        return None

    async def fake_fetch_one(query, values=None):
        if "FOR UPDATE" in str(query):  # the change guard's read of the row being changed
            return {"employee_id": "emp_test", "email": "employee@example.com", "role": "employee", "status": "active"}
        if "SELECT email FROM employees" in str(query):
            return {"email": "employee@example.com"}
        return None

    monkeypatch.setattr(employees_security_module.database, "execute", fake_execute)
    monkeypatch.setattr(employees_security_module.database, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(employees_security_module.database, "transaction", _no_transaction)
    monkeypatch.setattr(employees_security_module.database, "fetch_all", fake_fetch_all)

    res = client.delete(
        "/employees/emp_test",
        headers={"Authorization": "Bearer test-token"},
    )

    assert res.status_code == 200
    assert any(
        "UPDATE users SET active" in query and values.get("active") is False
        for query, values in calls
    )

