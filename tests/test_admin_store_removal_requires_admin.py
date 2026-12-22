"""DELETE /merchant/onboarding/{merchant_id}/stores/{store_id} is for admins on the employee side.

Removing a store disconnects it, and removing the last one takes the merchant out of public search. The route
used to accept every employee role, outsourced included. A refused caller must never reach the database.

The tokens are real signed JWTs: `test-token` is answered as an admin under pytest, so it could not show a refusal.
"""
from __future__ import annotations

from typing import Any, List

import pytest
from fastapi.testclient import TestClient

PATH = "/merchant/onboarding/merch_x/stores/store_x"


@pytest.fixture(scope="module")
def client() -> TestClient:
    import main

    return TestClient(main.app)


class _DatabaseSpy:
    """Stands in for the route module's database: records the first read, and finds no store."""

    def __init__(self) -> None:
        self.calls: List[Any] = []

    async def fetch_one(self, query: str, values: Any = None) -> None:
        self.calls.append(values)
        return None


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> _DatabaseSpy:
    import routes.merchant_onboarding_routes as module

    spy = _DatabaseSpy()
    monkeypatch.setattr(module, "database", spy)
    return spy


def _auth(role: str, **claims: Any) -> dict:
    from utils.auth import create_access_token

    token = create_access_token({"sub": "u1", "email": "u1@example.test", "role": role, **claims})
    return {"Authorization": f"Bearer {token}"}


EMPLOYEE = {"membership_type": "employee", "employee_id": "emp_x"}


@pytest.mark.parametrize("claims", [EMPLOYEE, {}], ids=["employee-membership", "no-membership-claim"])
@pytest.mark.parametrize("role", ["employee", "outsourced", "merchant", "agent"])
def test_a_role_that_is_not_admin_is_refused_before_the_database(client, db, role, claims):
    response = client.delete(PATH, headers=_auth(role, **claims))
    assert response.status_code == 403, response.text
    assert db.calls == []


@pytest.mark.parametrize(
    "claims",
    [{"membership_type": "merchant"}, {"membership_type": "agent"}, {"membership_type": "employee"}],
    ids=["merchant-membership", "agent-membership", "employee-without-an-id"],
)
def test_an_admin_role_without_an_employee_identity_is_still_refused(client, db, claims):
    response = client.delete(PATH, headers=_auth("admin", **claims))
    assert response.status_code == 403, response.text
    assert db.calls == []


def test_no_token_is_refused(client, db):
    assert client.delete(PATH).status_code in (401, 403)
    assert db.calls == []


@pytest.mark.parametrize("claims", [EMPLOYEE, {}], ids=["employee-membership", "no-membership-claim"])
@pytest.mark.parametrize("role", ["admin", "super_admin"])
def test_an_admin_reaches_the_store_lookup(client, db, role, claims):
    response = client.delete(PATH, headers=_auth(role, **claims))
    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Store not found for this merchant"
    assert db.calls == [{"store_id": "store_x", "merchant_id": "merch_x"}]
