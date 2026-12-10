"""Staff reads that join the agents table, against real Postgres, through the real routers.

Each selected a.name (some also a.email) from `agents a`. The agents table the app builds
(db/agents.py, create_all) has agent_name / owner_email; prod also carries an out-of-band `email`
column (probe 2026-09-24) but no `name`. Postgres refuses the column when it plans the statement,
so every call that reached the SELECT failed, whatever its filters. Both table shapes run here.

- GET /employee/payouts (portal "Money out") answered 500 "column a.name does not exist" on every
  call, the default status (`uploaded`) included (employee portal, 2026-12-10).
- GET /employee/agents/alerts answered 404 "Agent not found": GET /agents/{agent_id} was
  registered first and took "alerts" as an agent id. Once reachable, its select had the same
  defect, hidden by the handler's `except` that answers an empty list.
- GET /employee/protocols/usage-stats and /employee/protocols/adoption 500'd (no try).
- GET /employee/psp/routes/overview 500'd (no try).
- GET /admin/governance/pending-actions answered an empty list (services/agent_governance_service.py
  swallows the error).

The handlers that swallow errors answer 200 either way, so each test asserts the seeded rows come
back with the agent's name, not just a status code.

Tables come from their migrations' DDL (019 + 116 for agent_payouts, minus 116's two foreign keys
to tables these reads never join; the first CREATE TABLE in 008 / 009 / 010 for the rest), so each
select is planned against the columns those migrations create.

    DATABASE_URL=postgresql://localhost/pivota_employee_reads_test \\
        python3.11 -m pytest tests/test_agents_join_reads_postgres.py
"""

import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_MIGRATIONS = Path(__file__).resolve().parent.parent / "db" / "migrations"
EMPLOYEE = {"role": "employee", "email": "staff@example.com", "user_id": "u_staff"}

AGENT_A, AGENT_B = "agent_reads_alpha", "agent_reads_bravo"
MERCHANT = "merch_reads_one"
# migration file -> tables it creates that these reads use; created in this order, dropped in reverse.
_MIGRATION_TABLES = (
    ("009_agent_observability.sql", ("agent_alerts", "governance_actions_log")),
    ("008_agents_advanced_schema.sql", ("agent_protocols",)),
    ("010_payment_routing.sql", ("payment_routes", "payment_attempts", "protocol_events")),
)
_TABLES = (
    "protocol_events", "payment_attempts", "payment_routes", "agent_protocols",
    "governance_actions_log", "agent_alerts", "agent_payout_links", "agent_payouts",
    "merchant_onboarding", "agents",
)


def _assert_throwaway_database():
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname or m in DATABASE_URL for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop tables in {dbname!r}; throwaway only")


def _create_table_ddl(migration: str, table: str) -> str:
    # 008 / 009 / 010 each carry their body twice; the first CREATE TABLE is the one that runs.
    text = (_MIGRATIONS / migration).read_text()
    match = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\n\);", text, re.S)
    assert match, f"{migration} no longer creates {table}"
    return match.group(0)


def _mig116_statements():
    # 116's columns, NOT NULL drop and status check; its two FOREIGN KEYs point at
    # settlement_snapshots / billing_runs, which these reads never touch, so they are left out.
    text = (_MIGRATIONS / "116_extend_agent_payouts_monetization.sql").read_text()
    assert "$$" not in text, "116 grew a dollar-quoted body; splitting on ';' is no longer safe"
    # Comments first: the DOWN notes at the bottom are commented-out statements with their own ';'.
    sql = "\n".join(line for line in text.splitlines() if not line.strip().startswith("--"))
    statements = [chunk.strip() for chunk in sql.split(";")]
    statements = [s for s in statements if s and "REFERENCES" not in s]
    assert any("ADD COLUMN IF NOT EXISTS payee_type" in s for s in statements)
    return statements


async def _drop(database):
    for table in _TABLES:
        await database.execute(f"DROP TABLE IF EXISTS {table} CASCADE")


async def _build(database, shape):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    import db.agents as agents_db
    import db.merchant_onboarding as onboarding_db

    await _drop(database)
    dialect = postgresql.dialect()
    for table in (agents_db.agents, onboarding_db.merchant_onboarding):
        await database.execute(str(CreateTable(table).compile(dialect=dialect)))
        for index in table.indexes:
            await database.execute(str(CreateIndex(index).compile(dialect=dialect)))
    if shape == "model_columns_plus_prod_email":
        await database.execute("ALTER TABLE agents ADD COLUMN email VARCHAR(255)")
    async with database.connection() as connection:
        await connection.raw_connection.execute((_MIGRATIONS / "019_agent_payouts.sql").read_text())
        for migration, tables in _MIGRATION_TABLES:
            for table in tables:
                await connection.raw_connection.execute(_create_table_ddl(migration, table))
    for statement in _mig116_statements():
        await database.execute(statement)

    for agent_id, agent_name in ((AGENT_A, "Alpha Shopper"), (AGENT_B, "Bravo Shopper")):
        await database.execute(
            """
            INSERT INTO agents (agent_id, agent_name, agent_type, api_key, api_key_hash, is_active,
                                owner_email)
            VALUES (:agent_id, :agent_name, 'custom', :api_key, :api_key_hash, TRUE, :owner_email)
            """,
            {
                "agent_id": agent_id,
                "agent_name": agent_name,
                "api_key": f"redacted:{agent_id}",
                "api_key_hash": f"hash_{agent_id}",
                "owner_email": f"owner+{agent_id}@example.com",
            },
        )
    await database.execute(
        """
        INSERT INTO merchant_onboarding (merchant_id, business_name, contact_email)
        VALUES (:mid, 'Reads Test Store', 'store@example.com')
        """,
        {"mid": MERCHANT},
    )

    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    for agent_id, amount, status in (
        (AGENT_A, 12.50, "paid"),
        (AGENT_B, 7.25, "paid"),
        ("agent_reads_no_row", 3.00, "paid"),  # LEFT JOIN: a payout whose agent row is gone
        (AGENT_A, 99.00, "pending"),
        (AGENT_B, 41.00, "uploaded"),  # the list's default status
    ):
        await database.execute(
            """
            INSERT INTO agent_payouts (merchant_id, agent_id, amount, currency, status,
                                       period_start, period_end)
            VALUES (:mid, :aid, :amount, 'USD', :status, :start, :end)
            """,
            {
                "mid": MERCHANT,
                "aid": agent_id,
                "amount": amount,
                "status": status,
                "start": start,
                "end": start + timedelta(days=30),
            },
        )

    now = datetime.now(timezone.utc)
    for alert_id, agent_id, severity, resolved, age in (
        ("alert_reads_1", AGENT_A, "critical", False, timedelta(minutes=5)),
        ("alert_reads_2", AGENT_B, "warning", False, timedelta(minutes=10)),
        ("alert_reads_3", AGENT_B, "critical", True, timedelta(minutes=15)),
    ):
        await database.execute(
            """
            INSERT INTO agent_alerts (alert_id, agent_id, alert_type, severity, message, resolved,
                                      created_at)
            VALUES (:alert_id, :agent_id, 'high_error_rate', :severity, 'error rate above bar',
                    :resolved, :created_at)
            """,
            {
                "alert_id": alert_id,
                "agent_id": agent_id,
                "severity": severity,
                "resolved": resolved,
                "created_at": now - age,
            },
        )

    await database.execute(
        """
        INSERT INTO governance_actions_log (action_id, agent_id, action_type, triggered_by, reason,
                                            status, created_at)
        VALUES ('gov_reads_1', :agent_id, 'suspend', 'system', 'error rate above bar', 'pending', :ts),
               ('gov_reads_2', :agent_id, 'suspend', 'system', 'already handled', 'executed', :ts)
        """,
        {"agent_id": AGENT_B, "ts": now - timedelta(minutes=3)},
    )
    for event_id, agent_id, protocol in (
        ("pe_reads_1", AGENT_A, "ucp"),
        ("pe_reads_2", AGENT_A, "acp"),
        ("pe_reads_3", AGENT_B, "ucp"),
    ):
        await database.execute(
            """
            INSERT INTO protocol_events (event_id, agent_id, protocol_name, event_type, status, created_at)
            VALUES (:event_id, :agent_id, :protocol, 'request', 'completed', :ts)
            """,
            {"event_id": event_id, "agent_id": agent_id, "protocol": protocol, "ts": now - timedelta(hours=1)},
        )
    await database.execute(
        """
        INSERT INTO agent_protocols (agent_id, protocol_name, version, status, created_at)
        VALUES (:agent_id, 'ucp', '1.0', 'active', :ts)
        """,
        {"agent_id": AGENT_A, "ts": now - timedelta(days=1)},
    )
    await database.execute(
        """
        INSERT INTO payment_routes (route_id, agent_id, routing_strategy, is_active, updated_at)
        VALUES ('route_reads_1', :agent_id, 'priority', TRUE, :ts)
        """,
        {"agent_id": AGENT_B, "ts": now - timedelta(days=1)},
    )
    for attempt_id, status in (("pa_reads_1", "success"), ("pa_reads_2", "failed")):
        await database.execute(
            """
            INSERT INTO payment_attempts (attempt_id, route_id, agent_id, psp_name, status,
                                          response_time_ms, created_at)
            VALUES (:attempt_id, 'route_reads_1', :agent_id, 'stripe', :status, 120, :ts)
            """,
            {"attempt_id": attempt_id, "agent_id": AGENT_B, "status": status, "ts": now - timedelta(hours=2)},
        )


@pytest.fixture(params=["model_columns", "model_columns_plus_prod_email"])
async def db(request):
    from db.database import database

    _assert_throwaway_database()
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        await _build(database, request.param)
        yield database
    finally:
        await _drop(database)
        if not was_connected:
            await database.disconnect()


@pytest.fixture
def user():
    return dict(EMPLOYEE)


@pytest.fixture
async def client(db, user):
    import httpx
    from fastapi import FastAPI

    from routes.admin_governance import router as admin_governance_router
    from routes.employee_agent_mgmt import router as employee_agent_router
    from routes.employee_payouts import router as employee_payouts_router
    from routes.employee_routing_dashboard import router as employee_routing_dashboard_router
    from routes.protocol_routes import employee_router as employee_protocol_router
    from utils.auth import get_current_user

    app = FastAPI()
    for router in (
        employee_agent_router,
        employee_payouts_router,
        employee_protocol_router,
        employee_routing_dashboard_router,
        admin_governance_router,
    ):
        app.include_router(router)
    # get_current_employee / the role checks run for real on this user.
    app.dependency_overrides[get_current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_payouts_list_joins_the_real_agents_columns(client):
    # The portal's own call (Money out, "paid" tab).
    resp = await client.get("/employee/payouts", params={"status": "paid", "size": 200})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    by_agent = {item["agent_id"]: item for item in body["items"]}
    assert set(by_agent) == {AGENT_A, AGENT_B, "agent_reads_no_row"}
    assert by_agent[AGENT_A]["agent_name"] == "Alpha Shopper"
    assert by_agent[AGENT_A]["agent_email"] == f"owner+{AGENT_A}@example.com"
    assert by_agent[AGENT_B]["agent_name"] == "Bravo Shopper"
    assert by_agent[AGENT_A]["merchant_name"] == "Reads Test Store"
    assert by_agent["agent_reads_no_row"]["agent_name"] is None
    assert by_agent["agent_reads_no_row"]["agent_email"] is None
    assert body["total"] == 3
    assert body["summary"]["paid"]["count"] == 3


async def test_payouts_list_default_filter_and_sort_still_plan(client):
    resp = await client.get("/employee/payouts", params={"status": "pending", "sort_by": "amount"})

    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert [(i["agent_id"], i["agent_name"]) for i in items] == [(AGENT_A, "Alpha Shopper")]


async def test_alerts_list_is_reached_and_returns_the_seeded_alert(client):
    # The portal's own call (agent alerts, critical + open).
    resp = await client.get("/employee/agents/alerts", params={"resolved": "false", "severity": "critical"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Non-empty on purpose: the handler answers an empty list when its query fails.
    assert body["total"] == 1, body
    (alert,) = body["alerts"]
    assert alert["alert_id"] == "alert_reads_1"
    assert alert["agent_id"] == AGENT_A
    assert alert["agent_name"] == "Alpha Shopper"
    assert alert["severity"] == "critical"


async def test_alerts_list_without_severity_returns_every_open_alert(client):
    resp = await client.get("/employee/agents/alerts")

    assert resp.status_code == 200, resp.text
    alerts = resp.json()["alerts"]
    assert [a["alert_id"] for a in alerts] == ["alert_reads_1", "alert_reads_2"]
    assert {a["agent_name"] for a in alerts} == {"Alpha Shopper", "Bravo Shopper"}


async def test_payouts_list_default_status_plans_and_returns_rows(client):
    # No status: the handler defaults to `uploaded`. The bad column failed here too.
    resp = await client.get("/employee/payouts")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [(i["agent_id"], i["agent_name"], i["status"]) for i in body["items"]] == [
        (AGENT_B, "Bravo Shopper", "uploaded")
    ]
    assert body["items"][0]["agent_email"] == f"owner+{AGENT_B}@example.com"


async def test_protocol_usage_stats_top_agents_carry_the_agent_name(client):
    resp = await client.get("/employee/protocols/usage-stats")

    assert resp.status_code == 200, resp.text
    top = {a["agent_id"]: a for a in resp.json()["top_agents"]}
    assert top[AGENT_A]["agent_name"] == "Alpha Shopper"
    assert top[AGENT_A]["event_count"] == 2
    assert top[AGENT_B]["agent_name"] == "Bravo Shopper"


async def test_protocol_adoption_recent_activations_carry_the_agent_name(client):
    resp = await client.get("/employee/protocols/adoption")

    assert resp.status_code == 200, resp.text
    recent = resp.json()["recent_activations"]
    assert [(r["agent_id"], r["agent_name"]) for r in recent] == [(AGENT_A, "Alpha Shopper")]


async def test_routing_overview_routes_carry_the_agent_name(client):
    resp = await client.get("/employee/psp/routes/overview")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [(r["route_id"], r["agent_name"]) for r in body["top_performing_routes"]] == [
        ("route_reads_1", "Bravo Shopper")
    ]
    assert body["top_performing_routes"][0]["total_attempts"] == 2
    assert [(r["route_id"], r["agent_name"]) for r in body["recent_changes"]] == [
        ("route_reads_1", "Bravo Shopper")
    ]


async def test_governance_pending_actions_return_the_seeded_action(client, user):
    user["role"] = "admin"

    resp = await client.get("/admin/governance/pending-actions")

    assert resp.status_code == 200, resp.text
    actions = resp.json()["actions"]
    # Non-empty on purpose: get_pending_actions answers [] when its query fails.
    assert [(a["action_id"], a["agent_name"]) for a in actions] == [("gov_reads_1", "Bravo Shopper")]
