"""POST /admin/seller-holds/clear: dark, a signed-in admin only, a typed reason. The record itself is tested on Postgres
(tests/test_seller_live_admission_postgres.py)."""

from __future__ import annotations

import os
import re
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
BODY = {"domain": "www.examplestore.test", "reason": REASON, "owner_go_ref": GO, "record_ids": [3, 5]}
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
                                  {"brand": "x"}, {"cleared_by": "someone else"}, {"record_ids": []}, {"record_ids": [3, 3]},
                                  {"record_ids": ["3"]}, {"record_ids": [0]}, {"record_ids": [2 ** 63]}, {"record_ids": None},
                                  {"record_ids": [True]}, {"record_ids": [1.0]}, {"domain": 7}, {"record_ids": 3}])
async def test_a_bad_body_is_422_and_clears_nothing(monkeypatch, over):
    res, calls = await _post({**BODY, **over}, monkeypatch=monkeypatch)
    assert res.status_code == 422 and calls == []


async def test_the_person_is_the_tokens_and_the_reason_is_theirs(monkeypatch):
    res, calls = await _post({**BODY, "reason": f"  {REASON} "}, monkeypatch=monkeypatch)
    assert res.status_code == 200 and res.json()["clear_id"] == 7
    assert calls == [{"host": "www.examplestore.test", "reason": REASON, "owner_go_ref": GO,
                      "record_ids": [3, 5], "actor": "person-1", "actor_email": "p@example.test"}]


@pytest.mark.parametrize("user", [{"sub": " ", "email": "p@example.test"}, {"email": "p@example.test"}, {"sub": "person-1"},
                                  {"sub": "admin_key", "email": "admin_key@local"},
                                  {"sub": "ADMIN_KEY", "email": "p@example.test"}, {"sub": "person-1", "email": "admin_key@local"},
                                  {"sub": "admin_key\u200b", "email": "p@example.test"}, {"sub": "x" * 201, "email": "p@example.test"},
                                  {"sub": "person-1\nforged line", "email": "p@example.test"}, {"sub": {"a": 1}, "email": ["@"]},
                                  {"sub": "person-1", "email": "@"},
                                  {"sub": "person-1", "email": "p" * 309 + "@example.test"}, {"sub": 7, "email": "p@example.test"},
                                  {"sub": "test-user", "email": "test@example.com"}, {"sub": "person-1", "email": "person-1"}])
async def test_a_token_that_names_no_person_is_403(monkeypatch, user):
    res, calls = await _post(BODY, user=user, monkeypatch=monkeypatch)
    assert res.status_code == 403 and calls == []


TYPED = [(REASON, True), ("Le magasin a été revu par une personne", True), ("", False), ("ok", False), ("x" * 40, False),
         ("cleared cleared cleared cleared", False), ("TODO write the reason for this store", False),
         ("<reason for clearing this store>", False), ("{{reason}} for the store we reviewed", False),
         ("placeholder text for this store here", False), ("n/a this store was reviewed today", False),
         ("1234567890 1234567890 1234", False), ("the store was fixed", False), ("aa bb cc ddddddddddd", True),
         ("exactly20 chars or so", True), ("three words reviewed", False),
         ("store reviewed yesterday only", True), ("a b c d e f g h i j k l", False),
         ("The returns page\nwas read again and is fine", False), ("The returns page was read\x00 again and is fine", False),
         ("The returns page\u200b was read again and is fine", False), ("The returns\u202e page was read again and is fine", False),
         ("\uff1creason\uff1e for clearing this store", False), ("your  reason for clearing this store", False),
         ("   ab cd ef gh ij   ", False), ("ab cd ef gh " + "y" * 1988, True), ("ab cd ef gh " + "y" * 1989, False),
         # What was typed is measured as the table's CHECK measures it, without the spaces around it.
         ("ab cd ef gh " + "y" * 1988 + "  ", True), (" \ufb01ne \ufb01rst store ok x", False)]


@pytest.mark.parametrize("reason,typed", TYPED)
def test_a_blank_or_templated_reason_is_not_a_reason(reason, typed):
    assert hold_clear.reason_is_typed(reason) is typed


GOES = [(GO, True), ("https://claude.ai/artifact/abcdef#message-1", True), ("go-1", False), ("yes", False), ("", False),
        ("http://example.test/message/123456", False), ("https://x", False), ("https://example.test/a b c d e f", False),
        ("2026-12-01 owner said yes", False), ("2026-12-01T02:40Z", False), (GO + "\nmore", False), ("2026-12-01T02:40Z  two spaces", False),
        ("https://example.test/\x85aaaaaaa", False), ("https://example.test/\u200baaaaa", False), ("https://\x01example.test/aaaa", False),
        ("2026-12-01T02:40Z owner\x9f thread", False), ("2026-12-01T02:40Z \u6d88\u606f thread", False),
        ("2026-12-01T02:40Z xx", True), ("2026-12-01T02:40Z x", False),
        ("https://example.test/" + "m" * 459, True), ("https://example.test/" + "m" * 460, False)]


@pytest.mark.parametrize("ref,ok", GOES)
def test_the_owners_go_is_a_message_a_person_can_look_up(ref, ok):
    assert bool(hold_clear.OWNER_GO_REF.fullmatch(ref)) is ok


def _minute(**delta):
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) + timedelta(**delta)).strftime("%Y-%m-%dT%H:%MZ") + " owner thread"


@pytest.mark.parametrize("ref,ok", [(GO, True), ("https://claude.ai/artifact/abcdef#m", True), ("9999-99-99T99:99Z owner thread", False),
                                    ("2026-13-01T02:40Z owner thread", False), ("2026-12-01T24:40Z owner thread", False),
                                    ("2036-12-01T02:40Z owner thread", False), ("go-1", False)])
def test_the_minute_of_the_owners_go_is_a_real_one_that_has_passed(ref, ok):
    assert hold_clear.owner_go_is_a_message(ref) is ok


# The clock is read in the test, never at collection: a test id must not depend on when the suite was collected (every
# shard of the sweep collects it at its own moment), and a minute read at collection goes stale before the test runs.
@pytest.mark.parametrize("delta,ok", [({"hours": -1}, True), ({"minutes": 3}, True), ({"minutes": 10}, False), ({"days": 5}, False)],
                         ids=["an_hour_ago", "three_minutes_ahead", "ten_minutes_ahead", "five_days_ahead"])
def test_the_minute_of_the_owners_go_read_against_the_clock_now(delta, ok):
    assert hold_clear.owner_go_is_a_message(_minute(**delta)) is ok


@pytest.mark.parametrize("over,code", [({"actor": "ADMIN_KEY"}, "not_a_person"), ({"actor_email": "Admin_Key@local"}, "not_a_person"),
                                       ({"host": "example\x00store.test"}, "unregistrable_domain"),
                                       ({"host": "examplestore.test\u200b"}, "unregistrable_domain"),
                                       # The domain function alone trims these: only the printable check refuses them.
                                       ({"host": "\x01examplestore.test"}, "unregistrable_domain"),
                                       ({"host": "examplestore.test\n"}, "unregistrable_domain"),
                                       ({"owner_go_ref": "9999-99-99T99:99Z owner thread"}, "owner_go_not_a_message"),
                                       ({"actor": "admin_key"}, "not_a_person"), ({"actor_email": "x"}, "not_a_person"),
                                       ({"reason": "TODO"}, "reason_not_typed"), ({"owner_go_ref": "go-1"}, "owner_go_not_a_message")])
async def test_the_service_refuses_each_before_it_looks_at_anything(monkeypatch, over, code):
    monkeypatch.setattr(hold_clear._db_core, "IS_POSTGRES", True)
    with pytest.raises(hold_clear.ClearRefused) as caught:
        await hold_clear.clear_seller(**{"host": "examplestore.test", "reason": REASON, "owner_go_ref": GO, "record_ids": [3], "actor": "person-1",
                                         "actor_email": "p@example.test", **over})
    assert caught.value.code == code


@pytest.mark.parametrize("outcome,status", [(hold_clear.ClearRefused("nothing_to_clear"), 409),
                                            (hold_clear.ClearRefused("records_changed"), 409),
                                            (hold_clear.ClearRefused("reason_not_typed"), 422),
                                            (hold_clear.ClearRefused("unregistrable_domain"), 422),
                                            (hold_clear.ClearRefused("key_mismatch_database"), 422), (RuntimeError("db"), 503)])
async def test_refusals_and_faults(monkeypatch, outcome, status):
    res, _calls = await _post(BODY, outcome=outcome, monkeypatch=monkeypatch)
    assert res.status_code == status
    if status != 503:
        assert res.json() == {"detail": {"refused": outcome.code}}


async def test_a_failure_logs_the_exceptions_type_and_nothing_typed(monkeypatch, caplog):
    """A database error's text carries the whole row."""
    caplog.set_level("DEBUG")
    res, _calls = await _post(BODY, outcome=RuntimeError(f"Failing row contains (18, {REASON}, {GO}, p@example.test)"),
                              monkeypatch=monkeypatch)
    assert res.status_code == 503 and "RuntimeError" in caplog.text
    for typed in (REASON, GO, "p@example.test", "person-1", "examplestore", "Traceback"):
        assert typed not in caplog.text and typed not in res.text


async def test_a_made_clear_logs_the_record_and_the_person_only(monkeypatch, caplog):
    caplog.set_level("DEBUG")
    await _post(BODY, monkeypatch=monkeypatch)
    assert "seller hold cleared: record 7" in caplog.text
    for typed in (REASON, GO, "p@example.test", "person-1", "examplestore"):
        assert typed not in caplog.text


async def test_a_made_clear_logs_no_email_when_the_real_sign_ins_subject_is_one(monkeypatch, caplog):
    """The employee sign-in's own token: its subject is the employee's email. The real guard reads it."""
    import utils.auth as auth

    caplog.set_level("DEBUG")
    calls = []

    async def clear(**kw):
        calls.append(kw)
        return {"clear_id": 7}

    monkeypatch.setattr(hold_clear, "clear_seller", clear)
    monkeypatch.setenv(route.FLAG, "true")
    email = "anna@example.test"
    token = auth.create_access_token({"sub": email, "user_id": email, "email": email, "role": "admin"})
    app = FastAPI()
    app.include_router(route.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        res = await c.post(PATH, json=BODY, headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200, res.text
    assert calls[0]["actor"] == email and calls[0]["actor_email"] == email  # recorded
    assert email not in caplog.text and "anna" not in caplog.text  # and not logged


@pytest.mark.parametrize("body", [{**BODY, "secret@mail.test typed sentence": 1}, {**BODY, "record_ids": [{"typed sentence": 1}]},
                                  {**BODY, "domain": {"typed sentence": 1}}, {"typed sentence": 1}, ["typed sentence"],
                                  {**BODY, "reason": "typed sentence\x00", "record_ids": ["typed sentence"]}])
async def test_a_bad_bodys_answer_carries_nothing_that_was_typed(monkeypatch, caplog, body):
    caplog.set_level("DEBUG")
    res, calls = await _post(body, monkeypatch=monkeypatch)
    assert res.status_code == 422 and calls == []
    for text in (res.text, caplog.text):
        assert "typed sentence" not in text and "secret@mail" not in text
    assert set(res.json()["detail"]) == {"refused", "fields"}
    assert all(set(f) == {"loc", "type"} for f in res.json()["detail"]["fields"])


async def test_a_body_at_the_cap_is_read_and_one_byte_more_is_not(monkeypatch):
    monkeypatch.setenv(route.FLAG, "true")
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[require_admin] = lambda: {"sub": "person-1", "email": "p@example.test"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        for extra, status in ((0, 422), (1, 413)):
            res = await c.post(PATH, content=b"{" + b" " * (route.MAX_REQUEST_BYTES - 1 + extra))
            assert res.status_code == status
        res = await c.post(PATH, content=b"[" * 100_000)  # deeper than the parser goes
        assert res.status_code == 422


@pytest.mark.parametrize("n,ok", [(501, True), (route.MAX_RECORD_IDS, True), (route.MAX_RECORD_IDS + 1, False)])
async def test_a_seller_with_many_standing_records_can_still_be_cleared(monkeypatch, n, ok):
    ids = [9_000_000_000 + i for i in range(n)]
    res, calls = await _post({**BODY, "record_ids": ids}, monkeypatch=monkeypatch)
    assert (res.status_code == 200) is ok and len(calls) == int(ok)


def test_a_clear_waits_no_longer_than_a_person_would():
    assert 0 < hold_clear.LOCK_TIMEOUT_MS <= 2000


# ── the real app ─────────────────────────────────────────────────────────────────────────────────────────


async def _app(method, path, **kw):
    from main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t") as c:
        return await c.request(method, path, **kw)


def _steady(res):
    """The answer without what differs between any two answers of this app: the time and the request's own id."""
    return re.sub(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z|[0-9a-f]{8}-[0-9a-f-]{27}|req_[0-9a-z]+", "*", res.text)


BODIES = [{"json": BODY}, {"content": b"{bad", "headers": {"content-type": "application/json"}},
          {"content": b"\xff\xfe", "headers": {"content-type": "application/json"}},
          {"content": b"a=b", "headers": {"content-type": "text/plain"}}, {}]


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "TRACE"])
@pytest.mark.parametrize("path", [PATH, PATH + "/", route.PREFIX, route.PREFIX + "/other", "/internal/sellers/v1/mode",
                                  "/internal/sellers/v1/live-admission", "/internal/sellers/v1/full-checks", "/internal/sellers/v1"])
async def test_off_every_method_and_body_gets_what_an_absent_path_gets(monkeypatch, method, path):
    monkeypatch.delenv(route.FLAG, raising=False)
    monkeypatch.delenv("SELLER_ADMISSION_AGENT", raising=False)
    monkeypatch.setenv("SELLER_EXCLUSION_WRITE", "true")  # another surface's dial opens nothing here
    for kw in BODIES:
        absent = await _app(method, "/admin/no-such-surface", **kw)
        got = await _app(method, path, **kw)
        assert (got.status_code, _steady(got), sorted(got.headers)) == (404, _steady(absent), sorted(absent.headers)), (
            method, path, kw)


async def test_each_dial_opens_its_own_surface_only(monkeypatch):
    monkeypatch.setenv(route.FLAG, "true")
    monkeypatch.delenv("SELLER_ADMISSION_AGENT", raising=False)
    assert (await _app("POST", PATH, json=BODY)).status_code in (401, 403)
    assert (await _app("GET", "/internal/sellers/v1/mode")).status_code == 404
    monkeypatch.delenv(route.FLAG)
    monkeypatch.setenv("SELLER_ADMISSION_AGENT", "report")
    assert (await _app("POST", PATH, json=BODY)).status_code == 404
    assert (await _app("GET", "/internal/sellers/v1/mode")).status_code == 401


@pytest.mark.parametrize("kw", BODIES)
async def test_on_the_body_is_not_looked_at_before_the_sign_in(monkeypatch, kw):
    monkeypatch.setenv(route.FLAG, "true")
    assert (await _app("POST", PATH, **kw)).status_code in (401, 403)


@pytest.mark.parametrize("code,status", [("reason_not_typed", 422), ("records_changed", 409)])
async def test_the_admin_is_told_which_refusal_it_was_by_the_real_app(monkeypatch, code, status):
    from main import app

    async def clear(**_kw):
        raise hold_clear.ClearRefused(code)

    monkeypatch.setattr(hold_clear, "clear_seller", clear)
    monkeypatch.setenv(route.FLAG, "true")
    monkeypatch.setitem(app.dependency_overrides, require_admin, lambda: {"sub": "person-1", "email": "p@example.test"})
    res = await _app("POST", PATH, json=BODY)
    # The app's error layer answers every 422 as a 400 and keeps the detail beside its own envelope.
    assert (res.status_code, res.json()["detail"]["refused"]) == (400 if status == 422 else status, code)
    res = await _app("POST", PATH, content=b"{bad")
    assert (res.status_code, res.json()["detail"]["refused"]) == (400, "invalid_body")
    res = await _app("POST", PATH, json={**BODY, "reason": REASON * 4000})
    assert (res.status_code, res.json()["detail"]["refused"]) == (413, "payload_too_large")
    assert REASON not in res.text


def test_the_app_mounts_it_and_no_agent_path_imports_it():
    from pathlib import Path

    from main import app

    assert any(getattr(r, "path", "") == PATH for r in app.routes)
    repo = Path(__file__).resolve().parents[1]
    users = {p.relative_to(repo).as_posix() for d in ("services", "routes", "jobs", "db") for p in (repo / d).rglob("*.py")
             if "hold_clear" in p.read_text("utf-8", errors="ignore")}
    assert users == {"services/seller_admission/hold_clear.py", "routes/admin_seller_hold_clear.py"}
