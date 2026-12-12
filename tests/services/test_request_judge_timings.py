"""The request judge's call line reaches stdout, carries each role's call times, and the thinking level is a setting.

Why: on 12-10 the staging labelled run made ~47 judge calls and Cloud Logging held none of the `identity_request_judge`
lines: the module logs at INFO through a logger with no handler of its own, and the server never lowers the root
logger below WARNING. The old tests raised the level themselves (caplog.at_level), so they never saw the drop. The
first tests here run the REAL module in a FRESH interpreter, configured as the server is (no root handler, plus
middleware.structured_logging's dictConfig), and read its real stdout.

Synthetic data only (the judge test module's placeholder sides, .invalid hosts). No network, no model call."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from routes import identity_request_judge as route
from services import identity_judge_gemini as jg
from services import identity_request_judge as rj
from tests.services.test_identity_request_judge import (  # noqa: F401 -- `transport` is a fixture
    FakeAgent, answer, judge, model_reply, run, transport, view)

REPO = Path(__file__).resolve().parents[2]
THINKING_ENVS = (rj.MATCHER_THINKING_ENV, rj.SCEPTIC_THINKING_ENV)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for name in (rj.PROCESS_CONCURRENCY_ENV, rj.LANE_INTAKE_ENV, rj.CALL_BUDGET_ENV, rj.MAX_DEADLINE_ENV,
                 rj.GROUNDING_FLOOR_ENV, *THINKING_ENVS):
        monkeypatch.delenv(name, raising=False)
    rj._reset_process_slots()
    rj._reset_call_budget()
    rj._thinking_env_warned.clear()
    yield
    rj._reset_process_slots()
    rj._reset_call_budget()
    rj._thinking_env_warned.clear()


# --- the call line reaches stdout, as the server is configured ----------------------------------------------------

# How the web server sets logging up (infra/gcp/Dockerfile: `uvicorn main:app`, no --log-config): uvicorn applies its
# own LOGGING_CONFIG (no root key, disable_existing_loggers False) BEFORE it imports main, and main never calls
# setup_structured_logging (routes/scheduler_health.py, services/checkout_preflight.py say why). The other orders: no
# config at all, and a dictConfig AFTER the module was imported (it closes the handler but leaves it on the logger).
SETUPS = {
    "uvicorn_then_import": """
import logging.config, uvicorn.config
logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)
from services import identity_request_judge as rj
""",
    "no_config": """
from services import identity_request_judge as rj
""",
    "import_then_dictconfig": """
from services import identity_request_judge as rj
import logging.config, uvicorn.config
from middleware.structured_logging import setup_structured_logging
setup_structured_logging()
logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)
""",
}

CALL = """
import logging
assert not logging.getLogger().handlers and logging.getLogger().level == logging.WARNING  # as in the server
rj.log_call(request_id="zq-req", mode_="shadow", models={"matcher": "gemini-zq-m", "sceptic": "gemini-zq-s"},
            run={"results": [], "calls": 2, "deadline_hit": False,
                 "roles": {"matcher": rj.role_summary([("ok", 1.2)]), "sceptic": rj.role_summary([("timeout", 9.9)])}},
            stages_ms={"total_ms": 9900}, thinking={"matcher": "MEDIUM", "sceptic": "LOW"})
rj.logger.warning("identity_request_judge: zq warning")
"""


def run_server_like(tmp_path, setup):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HTTP_PROXY", "HTTPS_PROXY"))}
    env["PYTHONPATH"] = str(REPO)
    p = subprocess.run([sys.executable, "-c", SETUPS[setup] + CALL], cwd=tmp_path, env=env, capture_output=True,
                       text=True, timeout=120)
    assert p.returncode == 0, p.stderr[-2000:]
    return p


@pytest.mark.parametrize("setup", sorted(SETUPS))
def test_the_call_line_reaches_stdout_once_as_one_json_object(tmp_path, setup):
    p = run_server_like(tmp_path, setup)
    lines = [json.loads(ln) for ln in p.stdout.splitlines() if ln.strip().startswith("{")]
    calls = [ln for ln in lines if ln.get("event") == rj.LOG_EVENT]
    assert len(calls) == 1
    line = calls[0]
    assert line["request_id"] == "zq-req" and line["thinking"] == {"matcher": "MEDIUM", "sceptic": "LOW"}
    assert line["roles"]["sceptic"]["timeout"] == 1 and line["roles"]["matcher"]["ms_max"] == 1200
    assert "severity" not in line  # passed through as written: the line the old tests pinned
    assert rj.LOG_EVENT not in p.stderr


@pytest.mark.parametrize("setup", sorted(SETUPS))
def test_a_warning_reaches_stdout_once_with_its_severity(tmp_path, setup):
    p = run_server_like(tmp_path, setup)
    warns = [json.loads(ln) for ln in p.stdout.splitlines() if ln.strip().startswith("{") and '"severity"' in ln]
    assert warns == [{"severity": "WARNING", "message": "identity_request_judge: zq warning"}]
    assert "zq warning" not in p.stderr


def test_the_handler_is_installed_once():
    rj._install_stdout_handler()
    rj._install_stdout_handler()
    assert sum(1 for h in rj.logger.handlers if getattr(h, "_request_judge_stdout", False)) == 1
    assert rj.logger.getEffectiveLevel() == 20


# --- each role's call times -----------------------------------------------------------------------------------------

def test_role_summary_counts_each_ending_and_nearest_rank_times():
    got = rj.role_summary([("ok", 1.0), ("ok", 2.0), ("timeout", 9.95), ("error", 0.1), ("cancelled", 10.0)])
    assert got == {"calls": 5, "ok": 2, "timeout": 1, "error": 1, "cancelled": 1,
                   "ms_p50": 2000, "ms_p90": 10000, "ms_max": 10000}
    assert rj.role_summary([]) == {"calls": 0, "ok": 0, "timeout": 0, "error": 0, "cancelled": 0,
                                   "ms_p50": None, "ms_p90": None, "ms_max": None}
    assert rj.role_summary([("ok", 0.25)])["ms_p50"] == 250
    assert rj.role_summary([("ok", -1.0)])["ms_max"] == 0


def test_a_slow_sceptic_is_named_as_the_slow_role():
    j = judge(FakeAgent(delay=0.01), FakeAgent(delay=10))
    out = asyncio.run(run(j, [view(pid="p0"), view(pid="p1")], deadline_ms=300))
    assert out["deadline_hit"] is True
    m, s = out["roles"]["matcher"], out["roles"]["sceptic"]
    assert (m["calls"], m["ok"]) == (2, 2) and m["ms_max"] < 200
    assert s["calls"] == 2 and s["ok"] == 0 and s["timeout"] + s["cancelled"] == 2 and s["ms_max"] >= 200


def test_an_agent_timeout_and_an_agent_error_are_told_apart():
    j = judge(FakeAgent(error=rj.AgentTimeout("timeout")), FakeAgent(error=ValueError("bad")))
    out = asyncio.run(run(j, [view()]))
    assert out["roles"]["matcher"]["timeout"] == 1 and out["roles"]["matcher"]["error"] == 0
    assert out["roles"]["sceptic"]["error"] == 1 and out["roles"]["sceptic"]["timeout"] == 0


def test_a_pair_the_rules_end_calls_no_role():
    sized = view(b={**view()["b"], "title": "Glow Serum 50ml"})  # 30 ml vs 50 ml: the size veto ends it
    out = asyncio.run(run(judge(), [sized]))
    assert out["results"][0]["verdict"] == "not_shown"
    assert out["roles"] == {r: rj.role_summary([]) for r in rj.ROLES}


def test_log_call_writes_roles_and_thinking_only_when_given():
    out = asyncio.run(run(judge(), [view()]))
    line = rj.log_call(request_id="zq", mode_="shadow", run=out, models={}, stages_ms={},
                       thinking={"matcher": "LOW", "sceptic": "MEDIUM"})
    assert line["roles"]["matcher"]["ok"] == 1 and line["thinking"] == {"matcher": "LOW", "sceptic": "MEDIUM"}
    assert "thinking" not in rj.log_call(request_id="zq", mode_="shadow", run=out, models={}, stages_ms={})
    assert "roles" not in rj.log_call(request_id="zq", mode_="shadow", run={"results": []}, models={}, stages_ms={})


# --- the thinking level is a setting ------------------------------------------------------------------------------

def test_thinking_defaults_to_medium():
    assert rj.request_thinking() == (jg.DEFAULT_THINKING, jg.DEFAULT_THINKING) == ("MEDIUM", "MEDIUM")


@pytest.mark.parametrize("raw,want", [("low", "LOW"), (" LOW ", "LOW"), ("High", "HIGH"), ("", "MEDIUM")])
def test_thinking_reads_each_level_case_ignored(monkeypatch, raw, want):
    monkeypatch.setenv(rj.MATCHER_THINKING_ENV, raw)
    assert rj.request_thinking() == (want, "MEDIUM")
    monkeypatch.delenv(rj.MATCHER_THINKING_ENV)
    monkeypatch.setenv(rj.SCEPTIC_THINKING_ENV, raw)
    assert rj.request_thinking() == ("MEDIUM", want)


@pytest.mark.parametrize("raw", ["minimal", "none", "0", "LOWER"])
def test_an_unknown_thinking_level_is_the_default_with_one_warning(monkeypatch, caplog, raw):
    monkeypatch.setenv(rj.SCEPTIC_THINKING_ENV, raw)
    with caplog.at_level("WARNING", logger=rj.logger.name):
        assert rj.request_thinking() == ("MEDIUM", "MEDIUM")
        assert rj.request_thinking() == ("MEDIUM", "MEDIUM")
    msgs = [r.getMessage() for r in caplog.records if r.name == rj.logger.name]
    assert len(msgs) == 1 and rj.SCEPTIC_THINKING_ENV in msgs[0] and raw not in msgs[0].split(";")[1]


def test_from_env_sends_each_roles_level_to_the_model(monkeypatch, transport):
    monkeypatch.setenv(rj.MATCHER_THINKING_ENV, "low")
    transport["reply"] = lambda r: httpx.Response(200, json=model_reply(json.dumps(answer()), model="gemini-test-m"))
    j = rj.RequestJudge.from_env(post=transport["post"], matcher_model="gemini-test-m", sceptic_model="gemini-test-s")
    assert j.thinking == {"matcher": "LOW", "sceptic": "MEDIUM"}
    assert (j.matcher.thinking, j.sceptic.thinking) == ("LOW", "MEDIUM")
    asyncio.run(run(j, [view()]))
    sent = sorted(c["generationConfig"]["thinkingConfig"]["thinkingLevel"] for c in transport["calls"])
    assert sent == ["LOW", "MEDIUM"]


def test_a_judge_built_by_hand_logs_the_default_unless_told():
    assert judge().thinking == {"matcher": "MEDIUM", "sceptic": "MEDIUM"}
    assert judge(thinking={"matcher": "LOW", "sceptic": "LOW"}).thinking == {"matcher": "LOW", "sceptic": "LOW"}


def test_the_response_to_the_gateway_is_unchanged():
    # roles and thinking go to the log line only: the gateway's contract (fixtures) does not move
    src = Path(route.__file__).read_text()
    body = src[src.index("    return {\n        \"judge_version\""):]
    body = body[:body.index("\n    }\n")]
    assert "roles" not in body and "thinking" not in body
