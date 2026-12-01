"""POST /admin/seller-holds/clear: dark, a signed-in admin only, a typed reason. The record itself is tested on Postgres
(tests/test_seller_live_admission_postgres.py)."""

from __future__ import annotations

import os
import sys

import httpx
import pytest
from fastapi import FastAPI

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from routes import admin_seller_hold_clear as route  # noqa: E402
from services.seller_admission import hold_clear  # noqa: E402
from utils.auth import require_admin  # noqa: E402

BODY = {"domain": "www.examplestore.test", "reason": "reviewed the store", "owner_go_ref": "go-1"}
PATH = route.PREFIX + "/clear"


async def _post(body, *, user={"email": "p@example.test"}, flag="true", monkeypatch=None, outcome=None):  # noqa: B006
    calls = []

    async def clear(**kw):
        calls.append(kw)
        if isinstance(outcome, Exception):
            raise outcome
        return {"clear_id": 7, **kw}

    monkeypatch.setattr(hold_clear, "clear_seller", clear)
    if flag is None:
        monkeypatch.delenv(route.FLAG, raising=False)
    else:
        monkeypatch.setenv(route.FLAG, flag)
    app = FastAPI()
    app.include_router(route.router)
    if user is not None:
        app.dependency_overrides[require_admin] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        return await c.post(PATH, json=body), calls


@pytest.mark.parametrize("flag", [None, "", "false", "0", "shadow"])
@pytest.mark.parametrize("body", [BODY, {}, {"x": 1}])
async def test_off_is_a_404_whatever_is_sent_and_whoever_asks(monkeypatch, flag, body):
    for user in (None, {"email": "p@example.test"}):
        res, calls = await _post(body, flag=flag, user=user, monkeypatch=monkeypatch)
        assert (res.status_code, res.json(), calls) == (404, {"detail": "Not Found"}, [])


async def test_on_without_a_sign_in_is_refused(monkeypatch):
    res, calls = await _post(BODY, user=None, monkeypatch=monkeypatch)
    assert res.status_code in (401, 403) and calls == []


async def test_a_shared_admin_key_is_not_a_person(monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "k" * 40)
    monkeypatch.setenv(route.FLAG, "true")
    app = FastAPI()
    app.include_router(route.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        res = await c.post(PATH, json=BODY, headers={"X-Admin-Key": "k" * 40, "X-ADMIN-KEY": "k" * 40})
    assert res.status_code in (401, 403)


@pytest.mark.parametrize("over", [{"reason": "  "}, {"reason": "ab "}, {"reason": "x" * 2001}, {"owner_go_ref": " "}, {"domain": ""},
                                  {"brand": "x"}, {"cleared_by": "someone else"}])
async def test_a_bad_body_is_422_and_clears_nothing(monkeypatch, over):
    res, calls = await _post({**BODY, **over}, monkeypatch=monkeypatch)
    assert res.status_code == 422 and calls == []


async def test_the_person_is_the_tokens_and_the_reason_is_theirs(monkeypatch):
    res, calls = await _post({**BODY, "reason": "  reviewed the store "}, monkeypatch=monkeypatch)
    assert res.status_code == 200 and res.json()["clear_id"] == 7
    assert calls == [{"host": "www.examplestore.test", "reason": "reviewed the store", "owner_go_ref": "go-1",
                      "actor": "p@example.test"}]
    res, calls = await _post(BODY, user={"email": " "}, monkeypatch=monkeypatch)
    assert res.status_code == 403 and calls == []


@pytest.mark.parametrize("outcome,status", [(hold_clear.ClearRefused("nothing_to_clear"), 409),
                                            (hold_clear.ClearRefused("unregistrable_domain"), 422),
                                            (hold_clear.ClearRefused("key_mismatch_database"), 422), (RuntimeError("db"), 503)])
async def test_refusals_and_faults(monkeypatch, outcome, status):
    res, _calls = await _post(BODY, outcome=outcome, monkeypatch=monkeypatch)
    assert res.status_code == status


def test_the_app_mounts_it_and_no_agent_path_imports_it():
    from pathlib import Path

    from main import app

    assert any(getattr(r, "path", "") == PATH for r in app.routes)
    repo = Path(__file__).resolve().parents[1]
    users = {p.relative_to(repo).as_posix() for d in ("services", "routes", "jobs", "db") for p in (repo / d).rglob("*.py")
             if "hold_clear" in p.read_text("utf-8", errors="ignore")}
    assert users == {"services/seller_admission/hold_clear.py", "routes/admin_seller_hold_clear.py"}
