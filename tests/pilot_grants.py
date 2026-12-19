"""Private buyer grant fixtures for the two Reap route suites."""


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
