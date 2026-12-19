"""Apply the exact gated migration to the disposable test DB. No production runner."""
from pathlib import Path

from db.database import IS_POSTGRES, database
from db.sql_migrations import split_parts


async def install_marker():
    if IS_POSTGRES:
        path = Path(__file__).parents[1] / "db/migrations/337_pilot_vic_evidence.sql.disabled"
        [(_, mode, statements)] = split_parts(path.read_text())
        assert mode == "transaction"
        async with database.transaction():
            for statement in statements:
                await database.execute(statement)


async def mark_purchase(pid):
    await install_marker()
    await database.execute("UPDATE a2a_rail_purchases SET vic_evidence_required = TRUE WHERE id = :id", {"id": pid})


def grant_live_buyer(monkeypatch, app, agent, user_ref):
    import time
    import json
    from routes.agent_user_auth import AgentUserContext, get_agent_user_context
    from scripts.agent_access_grant import compile_grant

    issuer = "https://issuer.example"
    now = int(time.time())
    monkeypatch.setitem(app.dependency_overrides, get_agent_user_context,
                        lambda: AgentUserContext(agent_user_ref=user_ref, issuer=issuer, subject=user_ref))
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[agent, "chance", "pilot", 50]]))
    row = compile_grant(["pilot", [agent, issuer, "direct", user_ref], now + 300, True], now)
    monkeypatch.setenv("MCP_PILOT_BUYERS_JSON", json.dumps(row["MCP_PILOT_BUYERS_JSON"]))
