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

GO = "2026-12-01T02:40Z owner message in the seller admission thread"
REASON = "The returns page was read again and the store now names its company"
BODY = {"domain": "www.examplestore.test", "reason": REASON, "owner_go_ref": GO}
PATH = route.PREFIX + "/clear"


async def _post(body, *, user={"sub": "person-1", "email": "p@example.test"}, flag="true", monkeypatch=None, outcome=None):  # noqa: B006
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
    for user in (None, {"sub": "person-1", "email": "p@example.test"}):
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
    res, calls = await _post({**BODY, "reason": f"  {REASON} "}, monkeypatch=monkeypatch)
    assert res.status_code == 200 and res.json()["clear_id"] == 7
    assert calls == [{"host": "www.examplestore.test", "reason": REASON, "owner_go_ref": GO,
                      "actor": "person-1", "actor_email": "p@example.test"}]


@pytest.mark.parametrize("user", [{"sub": " ", "email": "p@example.test"}, {"email": "p@example.test"}, {"sub": "person-1"},
                                  {"sub": "admin_key", "email": "admin_key@local"},
                                  {"sub": "test-user", "email": "test@example.com"}, {"sub": "person-1", "email": "person-1"}])
async def test_a_token_that_names_no_person_is_403(monkeypatch, user):
    res, calls = await _post(BODY, user=user, monkeypatch=monkeypatch)
    assert res.status_code == 403 and calls == []


TYPED = [(REASON, True), ("Le magasin a été revu par une personne", True), ("", False), ("ok", False), ("x" * 40, False),
         ("cleared cleared cleared cleared", False), ("TODO write the reason for this store", False),
         ("<reason for clearing this store>", False), ("{{reason}} for the store we reviewed", False),
         ("placeholder text for this store here", False), ("n/a this store was reviewed today", False),
         ("1234567890 1234567890 1234", False)]


@pytest.mark.parametrize("reason,typed", TYPED)
def test_a_blank_or_templated_reason_is_not_a_reason(reason, typed):
    assert hold_clear.reason_is_typed(reason) is typed


GOES = [(GO, True), ("https://claude.ai/artifact/abcdef#message-1", True), ("go-1", False), ("yes", False), ("", False),
        ("http://example.test/message/123456", False), ("https://x", False), ("https://example.test/a b c d e f", False),
        ("2026-12-01 owner said yes", False), ("2026-12-01T02:40Z", False), (GO + "\nmore", False), ("2026-12-01T02:40Z  two spaces", False),
        ("https://example.test/" + "m" * 459, True), ("https://example.test/" + "m" * 460, False)]


@pytest.mark.parametrize("ref,ok", GOES)
def test_the_owners_go_is_a_message_a_person_can_look_up(ref, ok):
    assert bool(hold_clear.OWNER_GO_REF.fullmatch(ref)) is ok


@pytest.mark.parametrize("over,code", [({"actor": "admin_key"}, "not_a_person"), ({"actor_email": "x"}, "not_a_person"),
                                       ({"reason": "TODO"}, "reason_not_typed"), ({"owner_go_ref": "go-1"}, "owner_go_not_a_message")])
async def test_the_service_refuses_each_before_it_looks_at_anything(monkeypatch, over, code):
    with pytest.raises(hold_clear.ClearRefused) as caught:
        await hold_clear.clear_seller(**{"host": "examplestore.test", "reason": REASON, "owner_go_ref": GO, "actor": "person-1",
                                         "actor_email": "p@example.test", **over})
    assert caught.value.code == code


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
