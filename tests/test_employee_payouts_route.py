"""GET /employee/payouts must reach its handler and select columns the agents table has.

It answered 500 "column a.name does not exist" on every call (employee portal "Money out",
2026-12-10): the join selected a.name / a.email, and agents (db/agents.py) has agent_name /
owner_email. The Postgres twin, tests/test_employee_payouts_and_alerts_reads_postgres.py, plans
the select against the real tables.
"""

import re

from fastapi import FastAPI
from fastapi.testclient import TestClient

from db.agents import agents as agents_table
from routes import employee_payouts


class _RecordingDatabase:
    def __init__(self):
        self.queries = []

    async def fetch_all(self, query, values=None):
        self.queries.append(str(query))
        return []

    async def fetch_one(self, query, values=None):
        self.queries.append(str(query))
        return None


def test_payouts_list_reaches_the_handler_and_names_real_agents_columns(monkeypatch):
    from utils.auth import get_current_user

    fake = _RecordingDatabase()
    monkeypatch.setattr(employee_payouts, "database", fake)
    app = FastAPI()
    app.include_router(employee_payouts.router)
    app.dependency_overrides[get_current_user] = lambda: {"role": "employee", "user_id": "u_staff"}

    resp = TestClient(app).get("/employee/payouts", params={"status": "paid", "size": 200})

    assert resp.status_code == 200, resp.text
    assert resp.json()["items"] == []
    list_query = next(q for q in fake.queries if "LEFT JOIN agents a" in q)
    model_columns = {c.name for c in agents_table.columns}
    named = set(re.findall(r"\ba\.(\w+)", list_query))
    assert named <= model_columns, named - model_columns
    assert {"agent_name", "owner_email"} <= named
