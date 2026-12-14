"""The employee portal's agent buttons must land on a mounted route.

pivota-employee-portal lib/api-client.ts reactivateAgent() posts to
/employee/agents/{id}/reactivate, while the backend handler was only ever mounted at
/activate, so the portal's Reactivate button 404'd.
"""

from fastapi import FastAPI

from routes import employee_agent_mgmt


def _post_endpoint(path):
    app = FastAPI()
    app.include_router(employee_agent_mgmt.router)
    matches = [
        route
        for route in app.routes
        if getattr(route, "path", "") == path and "POST" in getattr(route, "methods", set())
    ]
    assert len(matches) == 1, f"{path}: {len(matches)} POST routes"
    return matches[0].endpoint


def test_portal_reactivate_path_is_served_by_the_activate_handler():
    assert _post_endpoint("/employee/agents/{agent_id}/reactivate") is employee_agent_mgmt.activate_agent
    assert _post_endpoint("/employee/agents/{agent_id}/activate") is employee_agent_mgmt.activate_agent


def test_portal_deactivate_path_is_served():
    assert _post_endpoint("/employee/agents/{agent_id}/deactivate") is employee_agent_mgmt.deactivate_agent


# GET /employee/agents/alerts answered 404 "Agent not found" (employee portal, 2026-12-10):
# GET /agents/{agent_id} was registered first and Starlette matched "alerts" as an agent id.


class _RecordingDatabase:
    """Stands in for routes.employee_agent_mgmt.database; records the SQL each handler sends."""

    def __init__(self):
        self.queries = []

    async def fetch_all(self, query, values=None):
        self.queries.append(str(query))
        return []

    async def fetch_one(self, query, values=None):
        self.queries.append(str(query))
        return None


def _get_routes(app):
    return [r for r in app.routes if "GET" in getattr(r, "methods", set())]


def test_no_static_get_path_is_shadowed_by_an_earlier_path_parameter():
    app = FastAPI()
    app.include_router(employee_agent_mgmt.router)
    routes = _get_routes(app)
    shadowed = []
    for i, later in enumerate(routes):
        if "{" in later.path:
            continue
        for earlier in routes[:i]:
            if "{" in earlier.path and earlier.path_regex.match(later.path):
                shadowed.append((later.path, earlier.path))
    assert shadowed == []


def test_alerts_path_reaches_the_alerts_handler(monkeypatch):
    from fastapi.testclient import TestClient

    from utils.auth import get_current_user

    fake = _RecordingDatabase()
    monkeypatch.setattr(employee_agent_mgmt, "database", fake)
    app = FastAPI()
    app.include_router(employee_agent_mgmt.router)
    app.dependency_overrides[get_current_user] = lambda: {"role": "employee", "user_id": "u_staff"}

    resp = TestClient(app).get("/employee/agents/alerts", params={"resolved": "false", "severity": "critical"})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "success", "alerts": [], "total": 0}
    (query,) = fake.queries
    assert "FROM agent_alerts al" in query
    assert "al.severity = :severity" in query
    # agents has agent_name / owner_email (db/agents.py); a.name / a.email do not exist.
    assert "a.agent_name" in query and "a.owner_email" in query
    assert "a.name " not in query and "a.email " not in query


def test_agent_id_path_still_reaches_the_details_handler(monkeypatch):
    from fastapi.testclient import TestClient

    from utils.auth import get_current_user

    fake = _RecordingDatabase()
    monkeypatch.setattr(employee_agent_mgmt, "database", fake)
    app = FastAPI()
    app.include_router(employee_agent_mgmt.router)
    app.dependency_overrides[get_current_user] = lambda: {"role": "employee", "user_id": "u_staff"}

    resp = TestClient(app).get("/employee/agents/agent_route_check")

    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "Agent not found"
    assert fake.queries == ["SELECT * FROM agents WHERE agent_id = :agent_id"]
