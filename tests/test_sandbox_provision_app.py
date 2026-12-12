"""provision_app.py: the provision service's own entry point (design rev 2.3, 4.1 "Entry point [C3]", build note
10 c). Pinned here without a database: the route set, what importing it pulls in (in a clean interpreter), and
the lifespan's four steps in order. The lifespan against real Postgres, with every main starter made to raise
and a DDL capture, is in tests/test_sandbox_provision_postgres.py.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from config import platform as P
from services import sandbox_provision_contract as c

_REPO = Path(__file__).resolve().parents[1]


def test_the_route_set_is_exactly_the_provision_ops_and_healthz():
    import provision_app

    got = set()
    for route in provision_app.app.routes:
        for method in getattr(route, "methods", None) or ():
            got.add((method, route.path))
    want = {("POST", c.op_path(op)) for op in c.OPS} | {("GET", c.HEALTHZ_PATH)}
    # FastAPI answers HEAD for every GET route on its own; nothing else may be there (no docs, no openapi).
    assert got - {("HEAD", c.HEALTHZ_PATH)} == want
    assert provision_app.app.openapi_url is None and provision_app.app.docs_url is None


_PROBE = r"""
import json, sys
import provision_app
mods = sorted(sys.modules)
print(json.dumps(mods))
"""


@pytest.fixture(scope="module")
def imported_modules():
    env = {k: v for k, v in os.environ.items() if not k.startswith(("K_", "CLOUD_RUN_", "RAILWAY_"))}
    env["PYTHONPATH"] = str(_REPO)
    out = subprocess.run([sys.executable, "-c", _PROBE], cwd=str(_REPO), env=env, capture_output=True, text=True,
                         timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_importing_provision_app_leaves_main_out(imported_modules):
    assert "main" not in imported_modules


def test_provision_app_imports_no_route_module_but_its_own(imported_modules):
    routes = sorted(m for m in imported_modules if m == "routes" or m.startswith("routes."))
    assert routes == ["routes", "routes.sandbox_provision"]


def test_provision_app_imports_no_worker_scheduler_or_job(imported_modules):
    """No scheduler library, and no project module that is a job, a worker, a scheduler or a background loop."""
    project_roots = {p.name[:-3] if p.name.endswith(".py") else p.name for p in _REPO.iterdir()}
    ours = [m for m in imported_modules if m.split(".")[0] in project_roots]
    assert "db" in project_roots and "db.database" in ours  # the walk sees the project

    def suspicious(name):
        low = name.lower()
        return (low.split(".")[0] in ("jobs", "workers", "orchestrator", "realtime", "main")
                or any(part in low for part in ("scheduler", "worker", "cron", "loop", "drainer", "supervisor",
                                                "webhook", "photos")))

    assert [m for m in ours if suspicious(m)] == []
    assert [m for m in imported_modules if m.split(".")[0] in ("apscheduler", "celery", "rq", "dramatiq")] == []


def test_no_ensure_ddl_helper_is_called_anywhere_in_the_service():
    import ast

    for rel in ("provision_app.py", "routes/sandbox_provision.py", "db/sandbox_provision_store.py",
                "services/pinned_fetch.py"):
        tree = ast.parse((_REPO / rel).read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", None) or getattr(node.func, "id", None) or ""
                assert not name.startswith("ensure_"), (rel, name)
                assert name not in ("upsert_issuer", "find_active_owner", "disable_issuer", "list_issuers_for_agent",
                                    "get_active_issuer", "list_active_registry", "dereference_jwks",
                                    "host_resolves_public_only"), (rel, name)


# --- the lifespan ---------------------------------------------------------------------------------------------


class FakeDb:
    def __init__(self, log):
        self.log = log
        self.is_connected = False

    async def connect(self):
        self.log.append("connect")
        self.is_connected = True

    async def disconnect(self):
        self.log.append("disconnect")
        self.is_connected = False


@pytest.fixture
def lifespan_env(monkeypatch):
    import provision_app
    from routes import sandbox_provision

    log = []
    for key in ("PIVOTA_ENV", "PIVOTA_PLATFORM", "K_SERVICE", "K_REVISION", "K_CONFIGURATION", "CLOUD_RUN_JOB",
                "CLOUD_RUN_EXECUTION"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(sandbox_provision, "database", FakeDb(log))

    async def connect(timeout, *, db):
        log.append("connect_with_timeout:%s" % timeout)
        await db.connect()

    monkeypatch.setattr(provision_app, "connect_database_with_timeout", connect)
    P.reset_platform_state()
    yield provision_app, log
    P.reset_platform_state()


async def test_the_lifespan_does_its_four_steps_in_order(lifespan_env, monkeypatch):
    provision_app, log = lifespan_env
    real_require = provision_app.require_platform_env
    monkeypatch.setattr(provision_app, "require_platform_env", lambda: log.append("platform") or real_require())
    monkeypatch.setattr(provision_app, "enforce_sandbox_guard", lambda: log.append("guard") or True)
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    async with provision_app.app.router.lifespan_context(provision_app.app):
        log.append("serving")
    assert log == ["platform", "guard", "connect_with_timeout:15", "connect", "serving", "disconnect"]


@pytest.mark.parametrize("label", [None, "production", "staging", "development"])
async def test_the_lifespan_refuses_anything_but_the_sandbox(lifespan_env, monkeypatch, label):
    provision_app, log = lifespan_env
    monkeypatch.setattr(provision_app, "enforce_sandbox_guard", lambda: log.append("guard") or True)
    if label:
        monkeypatch.setenv("PIVOTA_ENV", label)
    with pytest.raises(RuntimeError, match="only the sandbox"):
        async with provision_app.app.router.lifespan_context(provision_app.app):
            pass
    assert log == []


async def test_the_lifespan_runs_the_real_guard_before_connecting(lifespan_env, monkeypatch):
    from config.sandbox_guard import SandboxGuardRefused

    provision_app, log = lifespan_env
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    monkeypatch.setenv("REAP_API_BASE_URL", "https://api.reap.global")  # not a sandbox host: refused
    with pytest.raises(SandboxGuardRefused):
        async with provision_app.app.router.lifespan_context(provision_app.app):
            pass
    assert log == []


async def test_the_lifespan_on_a_managed_host_without_pivota_env_refuses(lifespan_env, monkeypatch):
    provision_app, log = lifespan_env
    monkeypatch.setenv("K_SERVICE", "provision")
    with pytest.raises(RuntimeError, match="cannot resolve"):
        async with provision_app.app.router.lifespan_context(provision_app.app):
            pass
    assert log == []


async def test_a_failed_connect_does_not_start(lifespan_env, monkeypatch):
    provision_app, log = lifespan_env
    monkeypatch.setattr(provision_app, "enforce_sandbox_guard", lambda: True)
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")

    async def down(timeout, *, db):
        raise TimeoutError()

    monkeypatch.setattr(provision_app, "connect_database_with_timeout", down)
    with pytest.raises(TimeoutError):
        async with provision_app.app.router.lifespan_context(provision_app.app):
            log.append("serving")
    assert "serving" not in log
