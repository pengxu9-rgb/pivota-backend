"""`POST /internal/identity/v1/judge` (routes/identity_request_judge.py), through the real app.

The real get_agent_context and the real service-caller check (only the key/agent lookups and the
rate/quota counters are stubbed, as in tests/test_agent_internal_merchant_facts.py on be#2969), the
real body validation, the real runner and the real rules. The agents are fakes, or the real async
agent on a fake transport: no socket is opened and no model is called.
Synthetic data only: placeholder brands and .invalid hosts."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Dict, Optional

import httpx
import pytest

import routes.agent_auth as agent_auth
from main import app
from routes import identity_request_judge as route
from services import identity_judge_gemini as jg
from services import identity_live_judge as lj
from services import identity_request_judge as rj
from services import identity_truth_set as ts

PATH = route.PATH

GATEWAY_KEY = "ak_live_" + "1d" * 32
PARTNER_KEY = "ak_live_" + "6e" * 32
GATEWAY_AGENT = "agent_gateway_identity_judge_test"
PARTNER_AGENT = "agent_identity_judge_partner"
AGENTS: Dict[str, Dict[str, Any]] = {
    GATEWAY_AGENT: {"agent_id": GATEWAY_AGENT, "agent_name": "Gateway", "is_active": True},
    PARTNER_AGENT: {"agent_id": PARTNER_AGENT, "agent_name": "Partner", "is_active": True},
}
KEYS = {GATEWAY_KEY: GATEWAY_AGENT, PARTNER_KEY: PARTNER_AGENT}

SENTINEL_TITLE = "Sentinelword Glow Serum 30ml"
LOOKUPS: list = []
STORED: Dict[str, Any] = {}
REAL_LOOKUP = rj.lookup_stored_platforms  # before the client fixture replaces it
SENTINEL_HOST = "sentinelhost-a.invalid"


def listing(title="Glow Serum 30ml", host="store-a.invalid", **kw) -> Dict[str, Any]:
    out = {"source": "shopify_door", "host": host, "url": f"https://{host}/products/p", "title": title,
           "variant_title": None, "brand": "Brand Alpha", "price": 20, "currency": "USD",
           "image_url": f"https://{host}/cdn/shop/files/p.jpg", "gtin": None, "product_id": "gid-1",
           "variant_id": "gid-2"}
    out.update(kw)
    return out


def body(**kw) -> Dict[str, Any]:
    out = {"request_id": "req-1", "market": "US", "deadline_ms": 1500,
           "anchor": listing(),
           "candidates": [listing(host="store-b.invalid", price=22),
                          listing("Glow Serum 50ml", host="store-c.invalid")]}
    out.update(kw)
    return out


def ok_answer():
    return {"same": True, "fields": {"brand": "agree", "line": "agree", "size": "agree",
                                     "shade": "not_applicable", "form": "agree"},
            "cites": ["a.title", "b.title"]}


class FakeAgent:
    def __init__(self):
        self.calls = []

    async def __call__(self, view, *, deadline, on_post=lambda: None):
        self.calls.append(view)
        on_post()
        return ok_answer()


@pytest.fixture()
def agents(monkeypatch):
    m, s = FakeAgent(), FakeAgent()
    made = []

    def make():
        made.append(1)
        return rj.RequestJudge(m, s, matcher_model="gemini-test-m", sceptic_model="gemini-test-s")

    monkeypatch.setattr(route, "_make_judge", make)
    return {"matcher": m, "sceptic": s, "made": made}


@pytest.fixture()
async def client(monkeypatch: pytest.MonkeyPatch):
    async def get_agent_by_key(api_key, metrics_out=None):
        agent_id = KEYS.get(api_key)
        return dict(AGENTS[agent_id]) if agent_id else None

    async def rate(agent_id, rate_limit=None):
        return True, 1, 60

    async def quota(agent_id, daily_quota=None):
        return True, 1, 1000

    async def stats(agent_id, increment_requests=1, **_):
        return None

    monkeypatch.setattr(agent_auth, "get_agent_by_key", get_agent_by_key)
    monkeypatch.setattr(agent_auth, "check_rate_limit", rate)
    monkeypatch.setattr(agent_auth, "check_daily_quota", quota)
    monkeypatch.setattr(agent_auth, "update_agent_stats", stats)

    async def no_records(ids, **_kw):
        LOOKUPS.append(sorted(ids))
        if STORED.get("fail"):
            raise RuntimeError("db down")
        return {k: v for k, v in STORED.items() if k in ids}

    LOOKUPS.clear()
    STORED.clear()
    monkeypatch.setattr(rj, "lookup_stored_platforms", no_records)
    monkeypatch.setenv("ISSUING_ASSERTION_VOUCHER_AGENT_IDS", GATEWAY_AGENT)
    monkeypatch.setenv(rj.MODE_ENV, "shadow")
    monkeypatch.setenv(rj.LANE_INTAKE_ENV, "on")
    monkeypatch.delenv(rj.PROCESS_CONCURRENCY_ENV, raising=False)
    rj._reset_process_slots()
    rj._intake_warned[0] = False
    rj._on_held_warned[0] = False
    rj._reset_call_budget()
    monkeypatch.delenv(rj.CALL_BUDGET_ENV, raising=False)
    monkeypatch.delenv(rj.MATCHER_MODEL_ENV, raising=False)
    monkeypatch.delenv(rj.SCEPTIC_MODEL_ENV, raising=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def post(client, payload: Any, *, key: Optional[str] = GATEWAY_KEY, raw: Optional[bytes] = None, **headers):
    out = {"Content-Type": "application/json", **headers}
    if key is not None:
        out["X-API-Key"] = key
    return await client.post(PATH, content=raw if raw is not None else json.dumps(payload).encode(), headers=out)


def refusal(res) -> Dict[str, Any]:
    """The route's own content. The app's error middleware wraps a 4xx/5xx; the route's content is `detail`."""
    b = res.json()
    return b["detail"] if isinstance(b, dict) and isinstance(b.get("detail"), dict) else b


# --- registration and auth --------------------------------------------------------------------

def test_the_route_is_registered_with_the_agent_auth_dependency():
    methods = {m for r in app.routes if getattr(r, "path", None) == PATH for m in getattr(r, "methods", ())}
    assert methods == {"POST"}
    deps = [d.call for r in app.routes if getattr(r, "path", None) == PATH for d in r.dependant.dependencies]
    assert agent_auth.get_agent_context in deps


async def test_no_key_is_401(client, agents):
    res = await post(client, body(), key=None)
    assert res.status_code == 401 and agents["made"] == []


async def test_an_unknown_key_is_refused(client, agents):
    res = await post(client, body(), key="ak_live_" + "99" * 32)
    assert res.status_code in (401, 403) and agents["made"] == []


async def test_an_agent_that_is_not_a_pivota_service_is_403(client, agents):
    res = await post(client, body(), key=PARTNER_KEY)
    assert (res.status_code, refusal(res)) == (403, {"error": "service_caller_required"})
    assert agents["made"] == [] and agents["matcher"].calls == []


# --- the switch -------------------------------------------------------------------------------

@pytest.mark.parametrize("value", [None, "", "off", "OFF", "1", "true", "enabled"])
async def test_off_is_404_before_the_body_is_read(client, agents, monkeypatch, value):
    if value is None:
        monkeypatch.delenv(rj.MODE_ENV, raising=False)
    else:
        monkeypatch.setenv(rj.MODE_ENV, value)
    for raw in (None, b"{not json"):
        res = await post(client, body(), raw=raw)
        assert (res.status_code, refusal(res)) == (404, {"error": "judge_off"})
    assert agents["made"] == []


@pytest.mark.parametrize("value,mode", [("shadow", "shadow"), ("on", "on"), (" On ", "on")])
async def test_shadow_and_on_judge_alike_and_echo_the_mode(client, agents, monkeypatch, value, mode):
    monkeypatch.setattr(rj, "REQUEST_JUDGE_ON_PERMITTED", True)
    monkeypatch.setenv(rj.MODE_ENV, value)
    res = await post(client, body())
    assert res.status_code == 200
    out = res.json()
    assert set(out) == {"judge_version", "models", "prompt_versions", "mode", "deadline_hit", "results"}
    assert out["mode"] == mode and out["deadline_hit"] is False and out["judge_version"] == rj.JUDGE_VERSION
    assert out["models"] == {"matcher": "gemini-test-m", "sceptic": "gemini-test-s"}
    assert out["prompt_versions"] == {"matcher": "p1", "sceptic": "p2"}
    r0, r1 = out["results"]
    assert set(r0) == {"index", "verdict", "reasons", "fields", "grain", "view_version", "elapsed_ms"}
    assert r0["view_version"] == "ts1"
    assert (r0["index"], r0["verdict"], r0["reasons"], r0["grain"]) == (0, "likely", ["unknown:image"], "variant")
    assert (r1["index"], r1["verdict"], r1["reasons"]) == (1, "not_shown", ["veto:size"])
    assert len(agents["matcher"].calls) == 1  # the vetoed candidate made no call


async def test_the_mode_is_read_per_call(client, agents, monkeypatch):
    monkeypatch.setattr(rj, "REQUEST_JUDGE_ON_PERMITTED", True)
    monkeypatch.setenv(rj.MODE_ENV, "off")
    assert (await post(client, body())).status_code == 404
    monkeypatch.setenv(rj.MODE_ENV, "on")
    assert (await post(client, body())).json()["mode"] == "on"


async def test_the_agents_see_the_listing_fields_the_judge_reads(client, agents):
    await post(client, body())
    v = agents["matcher"].calls[0]
    assert v["pair_id"] == "req-1#0"
    assert list(v["a"]) == ["brand", "currency", "host", "image_url", "price", "title", "url"]  # sorted, None dropped
    assert v["a"]["host"] == "store-a.invalid" and v["b"]["host"] == "store-b.invalid"
    assert v["b"]["price"] == 22.0 and isinstance(v["b"]["price"], float)
    assert v["sources"] == {"a": "shopify_door", "b": "shopify_door"}


async def test_a_non_shopify_candidate_is_source_terms_and_makes_no_call(client, agents):
    plain = listing(host="store-d.invalid", source="pivota_catalog", url="https://store-d.invalid/p",
                    image_url="https://img.store-d.invalid/p.jpg")
    res = await post(client, body(candidates=[plain]))
    assert res.json()["results"][0]["reasons"] == ["source_terms"] and agents["matcher"].calls == []


async def test_equal_models_answer_judge_misconfigured(client, monkeypatch):
    monkeypatch.setenv(rj.MATCHER_MODEL_ENV, "gemini-3.8-flash")  # the sceptic's default
    res = await post(client, body())
    assert (res.status_code, refusal(res)) == (503, {"error": "judge_misconfigured"})


async def test_the_real_agents_use_the_request_path_models(client, monkeypatch):
    seen = []

    async def fake_post(model, request, timeout_s):
        seen.append((model, timeout_s))
        return {"modelVersion": model, "candidates": [
            {"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(ok_answer())}]}}]}

    monkeypatch.setattr(rj, "vertex_post_async", fake_post)
    res = await post(client, body(deadline_ms=99999))
    assert res.json()["results"][0]["verdict"] == "likely"
    assert sorted(m for m, _ in seen) == ["gemini-3.8-flash", "gemini-4-hydrogen"]
    assert all(0 < t <= rj.MAX_DEADLINE_MS / 1000 for _, t in seen)  # the server cap


# --- the body ---------------------------------------------------------------------------------

def _with(path, value):
    b = body()
    target = b
    for p in path[:-1]:
        target = target[p]
    if value is KeyError:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return b


@pytest.mark.parametrize("payload", [
    _with(("request_id",), KeyError),
    _with(("request_id",), ""),
    _with(("request_id",), 7),
    _with(("request_id",), "req 1"),
    _with(("request_id",), "req/1"),
    _with(("request_id",), "r" * 129),
    _with(("request_id",), "r\u00e9q"),
    _with(("market",), "us"),
    _with(("market",), "USA"),
    _with(("market",), None),
    _with(("deadline_ms",), 0),
    _with(("deadline_ms",), "1500"),
    _with(("deadline_ms",), 1.5),
    _with(("deadline_ms",), True),
    _with(("candidates",), []),
    _with(("candidates",), [listing()] * 9),
    _with(("anchor",), "a listing"),
    _with(("anchor", "title"), "x" * 2001),
    _with(("anchor", "title"), 12),
    _with(("anchor", "title"), None),
    _with(("anchor", "host"), KeyError),
    _with(("anchor", "source"), "somewhere_else"),
    _with(("anchor", "brand"), ["Brand Alpha"]),
    _with(("anchor", "price"), "20"),
    _with(("anchor", "price"), True),
    _with(("anchor", "gtin"), "1" * 2001),
    _with(("anchor", "colour"), "red"),
    _with(("extra",), 1),
    [body()],
])
async def test_a_malformed_body_is_400_and_never_judged(client, agents, payload):
    res = await post(client, payload)
    got = refusal(res)
    assert res.status_code == 400 and got["error"] == "invalid_body"
    assert agents["made"] == []


@pytest.mark.parametrize("raw", [
    b"{not json",
    b"",
    json.dumps(body()).replace('"Glow Serum 30ml"', '"Glow \\ud800 Serum"', 1).encode(),  # a lone surrogate
    json.dumps(body()).replace('"price": 22', '"price": NaN', 1).encode(),
    json.dumps(body()).replace('"price": 22', '"price": Infinity', 1).encode(),
])
async def test_a_body_json_cannot_carry_cleanly_is_400(client, agents, raw):
    res = await post(client, None, raw=raw)
    assert res.status_code == 400 and refusal(res)["error"] == "invalid_body"
    assert agents["made"] == []


async def test_a_refusal_names_locations_never_values(client, agents):
    res = await post(client, _with(("anchor", "title"), "Sentinelword " + "x" * 2001))
    text = res.text
    assert res.status_code == 400 and "Sentinelword" not in text
    assert {"loc": "anchor.title", "type": "string_too_long"} in refusal(res)["fields"]


async def test_an_oversize_request_is_413(client, agents):
    res = await post(client, body(), **{"Content-Length": str(route.MAX_REQUEST_BYTES + 1)})
    assert (res.status_code, refusal(res)) == (413, {"error": "payload_too_large"})
    assert agents["made"] == []


async def test_eight_candidates_and_a_2000_character_title_are_accepted(client, agents):
    res = await post(client, body(candidates=[listing(host=f"s{i}.invalid", title="Glow Serum 30ml " + "y" * 1984)
                                              for i in range(8)]))
    assert res.status_code == 200 and len(res.json()["results"]) == 8


# --- the log line -----------------------------------------------------------------------------

async def test_one_log_line_per_call_without_listing_text(client, agents, caplog):
    b = body(anchor=listing(SENTINEL_TITLE, host=SENTINEL_HOST, price=31.17, variant_title="Sentinelvariant"),
             candidates=[listing(SENTINEL_TITLE, host="sentinelhost-b.invalid", price=33.33)])
    with caplog.at_level(logging.INFO, logger=rj.logger.name):
        res = await post(client, b)
    assert res.status_code == 200
    lines = [r for r in caplog.records if r.name == rj.logger.name]
    assert len(lines) == 1
    msg = lines[0].getMessage()
    for text in ("Sentinelword", "sentinelhost", "Sentinelvariant", "31.17", "33.33", "https://", "gid-"):
        assert text not in msg
    line = json.loads(msg)
    assert line["event"] == "identity_request_judge" and line["request_id"] == "req-1" and line["mode"] == "shadow"
    assert line["by_verdict"] == {"confirmed": 0, "likely": 1, "not_shown": 0}
    assert line["models"] == {"matcher": "gemini-test-m", "sceptic": "gemini-test-s"}
    assert set(line["stages_ms"]) == {"parse_ms", "platform_lookup_ms", "rules_ms", "agents_ms", "total_ms"}
    assert line["deadline_hit"] is False


async def test_the_call_line_names_each_roles_times_and_thinking(client, monkeypatch, caplog):
    m, s_ = FakeAgent(), FakeAgent()
    monkeypatch.setattr(route, "_make_judge", lambda: rj.RequestJudge(
        m, s_, matcher_model="gemini-test-m", sceptic_model="gemini-test-s",
        thinking={"matcher": "LOW", "sceptic": "MEDIUM"}))
    with caplog.at_level(logging.INFO, logger=rj.logger.name):
        res = await post(client, body())
    assert res.status_code == 200
    assert "roles" not in res.json() and "thinking" not in res.json()  # the log line only: the gateway's reply is as before
    line = json.loads([r.getMessage() for r in caplog.records if r.name == rj.logger.name][0])
    assert line["thinking"] == {"matcher": "LOW", "sceptic": "MEDIUM"}
    assert line["roles"]["matcher"]["calls"] == line["roles"]["sceptic"]["calls"] == 1
    assert line["roles"]["matcher"]["ok"] == 1 and isinstance(line["roles"]["sceptic"]["ms_max"], int)


async def test_a_slow_judge_answers_inside_the_deadline(client, monkeypatch):
    class Slow:
        async def __call__(self, view, *, deadline, on_post):
            await asyncio.sleep(10)

    monkeypatch.setattr(route, "_make_judge", lambda: rj.RequestJudge(
        Slow(), Slow(), matcher_model="gemini-test-m", sceptic_model="gemini-test-s"))
    res = await asyncio.wait_for(post(client, body(deadline_ms=150)), 3)
    out = res.json()
    assert out["deadline_hit"] is True and out["results"][0]["reasons"] == ["deadline"]
    assert out["results"][1]["reasons"] == ["veto:size"]


# --- review follow-ups ------------------------------------------------------------------------

async def test_a_partner_key_with_the_judge_off_is_403_not_404(client, agents, monkeypatch):
    monkeypatch.setenv(rj.MODE_ENV, "off")
    res = await post(client, body(), key=PARTNER_KEY)
    assert (res.status_code, refusal(res)) == (403, {"error": "service_caller_required"})


async def test_a_streamed_body_over_the_cap_without_a_length_is_413(client, agents):
    chunk = b" " * (64 * 1024)
    sent = []

    async def stream():
        yield b'{"request_id": "req-1", "pad": "'
        for _ in range(route.MAX_REQUEST_BYTES // len(chunk) + 2):
            sent.append(1)
            yield chunk
        yield b'"}'

    res = await client.post(PATH, content=stream(), headers={"Content-Type": "application/json",
                                                             "X-API-Key": GATEWAY_KEY})
    assert (res.status_code, refusal(res)) == (413, {"error": "payload_too_large"})
    assert agents["made"] == []


async def test_a_partner_input_anchor_is_judged_as_product_text_only(client, agents, caplog):
    anchor = listing(source="partner_input", host="partner-shop.invalid", title="Sentinelpartner Glow Serum 30ml",
                     variant_title="Sentinelshade", price=19.5, gtin="00012345678905")
    with caplog.at_level(logging.INFO, logger=rj.logger.name):
        res = await post(client, body(anchor=anchor))
    r0, r1 = res.json()["results"]
    assert (r0["verdict"], r0["view_version"]) == ("likely", "pa2") and "unknown:price" in r0["reasons"]
    assert r1["reasons"] == ["veto:size"]
    seen = agents["matcher"].calls[0]["a"]
    assert seen == {"brand": "Brand Alpha", "title": "Sentinelpartner Glow Serum 30ml", "variant_title": "Sentinelshade"}
    line = json.loads([x for x in caplog.records if x.name == rj.logger.name][0].getMessage())
    assert line["partner_anchor_pairs"] == 2
    assert "Sentinel" not in json.dumps(line) and "partner-shop" not in json.dumps(line)


@pytest.mark.parametrize("missing", ["absent", "null"])
async def test_a_partner_input_anchor_needs_no_host_and_no_link(client, agents, missing):
    """The owner's "Partner's three fields" (2026-12-02): the gateway sends a partner line as brand, title and variant
    title only. With no host and no link it is judged as before, and only those three fields reach the agents."""
    anchor = {"source": "partner_input", "title": "Sentinelpartner Glow Serum 30ml", "brand": "Brand Alpha",
              "variant_title": "Sentinelshade"}
    if missing == "null":
        anchor.update(host=None, url=None)
    res = await post(client, body(anchor=anchor))
    assert res.status_code == 200
    r0 = res.json()["results"][0]
    assert r0["view_version"] == "pa2"
    assert agents["matcher"].calls[0]["a"] == {"brand": "Brand Alpha", "title": "Sentinelpartner Glow Serum 30ml",
                                              "variant_title": "Sentinelshade"}


@pytest.mark.parametrize("source", ["pivota_catalog", "shopify_global_catalog", "shopify_door"])
@pytest.mark.parametrize("side", ["anchor", "candidate"])
@pytest.mark.parametrize("field", ["host", "url"])
async def test_every_other_listing_still_names_its_host_and_its_link(client, agents, source, side, field):
    bare = {k: v for k, v in listing(source=source).items() if k != field}
    payload = body(anchor=bare) if side == "anchor" else body(candidates=[bare])
    res = await post(client, payload)
    assert (res.status_code, refusal(res)["error"]) == (400, "invalid_body")
    assert agents["made"] == []
    nulled = body(anchor={**listing(source=source), field: None}) if side == "anchor" else \
        body(candidates=[{**listing(source=source), field: None}])
    assert (await post(client, nulled)).status_code == 400


async def test_a_partner_input_candidate_with_no_link_is_still_source_terms(client, agents):
    cand = {"source": "partner_input", "title": "Glow Serum 30ml", "brand": "Brand Alpha"}
    res = await post(client, body(candidates=[cand]))
    assert res.json()["results"][0]["reasons"] == ["source_terms"] and agents["matcher"].calls == []


async def test_a_partner_input_candidate_is_source_terms(client, agents):
    res = await post(client, body(candidates=[listing(host="store-b.invalid", source="partner_input")]))
    assert res.json()["results"][0]["reasons"] == ["source_terms"] and agents["matcher"].calls == []


@pytest.mark.parametrize("source,plain_ok", [("pivota_catalog", False), ("shopify_global_catalog", True),
                                             ("shopify_door", True)])
async def test_declared_sources_and_the_shopify_rule(client, agents, source, plain_ok):
    plain = listing(host="store-d.invalid", source=source, url="https://store-d.invalid/p",
                    image_url="https://img.store-d.invalid/p.jpg", product_id="pd-plain")
    hotlink = listing(host="store-f.invalid", source=source, image_url="https://cdn.shopify.com/s/files/1/p.jpg",
                      product_id="pd-hot")
    own = listing(host="store-e.invalid", source=source, product_id="pd-own")
    res = await post(client, body(candidates=[plain, hotlink, own]))
    reasons = [r["reasons"] for r in res.json()["results"]]
    assert reasons[2] == ["unknown:image"]
    assert reasons[0] == (["unknown:image"] if plain_ok else ["source_terms"])
    assert reasons[1] == ["unknown:image"]  # pivota_catalog with no stored record: the cdn image fallback
    # the lookup runs only for pivota_catalog listings, once, with all their ids
    assert LOOKUPS == ([["pd-hot", "pd-own", "pd-plain"]] if source == "pivota_catalog" else [])


async def test_a_stored_non_shopify_catalog_listing_is_refused_even_with_a_shopify_image(client, agents):
    STORED.update({"pd-wix": "not_shopify", "pd-shop": "shopify"})
    scored = dict(source="pivota_catalog", url="https://store-s.invalid/products/p",
                  image_url="https://cdn.shopify.com/s/files/1/p.jpg?v=123")
    res = await post(client, body(candidates=[
        listing(host="store-s.invalid", product_id="pd-wix", **scored),
        listing(host="store-t.invalid", product_id="pd-shop", source="pivota_catalog",
                url="https://store-t.invalid/p", image_url="https://img.store-t.invalid/p.jpg"),
        listing(host="store-u.invalid", product_id=None, **scored)]))
    assert [r["reasons"] for r in res.json()["results"]] == [["source_terms"], ["unknown:image"], ["unknown:image"]]
    assert LOOKUPS == [["pd-shop", "pd-wix"]]


async def test_a_failed_platform_lookup_refuses_the_catalog_sides_only(client, agents):
    STORED["fail"] = True
    res = await post(client, body(candidates=[listing(host="store-s.invalid", product_id="pd-1", source="pivota_catalog"),
                                              listing(host="store-b.invalid")]))
    assert [r["reasons"] for r in res.json()["results"]] == [["source_terms"], ["unknown:image"]]


async def test_no_catalog_listing_means_no_lookup(client, agents):
    await post(client, body())
    assert LOOKUPS == []


async def test_on_is_held_as_shadow_in_code(client, agents, monkeypatch):
    monkeypatch.setenv(rj.MODE_ENV, "on")
    res = await post(client, body())
    assert res.status_code == 200 and res.json()["mode"] == "shadow"


async def test_on_without_lane_intake_is_judged_and_echoed_as_shadow(client, agents, monkeypatch):
    monkeypatch.setattr(rj, "REQUEST_JUDGE_ON_PERMITTED", True)
    monkeypatch.setenv(rj.MODE_ENV, "on")
    monkeypatch.delenv(rj.LANE_INTAKE_ENV, raising=False)
    res = await post(client, body())
    assert res.status_code == 200 and res.json()["mode"] == "shadow"
    monkeypatch.setenv(rj.LANE_INTAKE_ENV, "on")
    assert (await post(client, body())).json()["mode"] == "on"


async def test_auth_time_counts_against_the_deadline(client, monkeypatch):
    real = agent_auth.get_agent_by_key

    async def slow_lookup(api_key, metrics_out=None):
        await asyncio.sleep(0.25)
        return await real(api_key, metrics_out)

    monkeypatch.setattr(agent_auth, "get_agent_by_key", slow_lookup)

    class Quick:
        async def __call__(self, view, *, deadline, on_post):
            await asyncio.sleep(0.15)
            return ok_answer()

    monkeypatch.setattr(route, "_make_judge", lambda: rj.RequestJudge(
        Quick(), Quick(), matcher_model="gemini-test-m", sceptic_model="gemini-test-s"))
    # 400 ms less the 50 ms margin: the key lookups (two, 0.25 s each) leave no time for 0.15 s agents
    res = await asyncio.wait_for(post(client, body(deadline_ms=400)), 5)
    out = res.json()
    assert out["deadline_hit"] is True and out["results"][0]["reasons"] == ["deadline"]


def test_started_at_is_the_first_dependency():
    deps = [d.call for r in app.routes if getattr(r, "path", None) == PATH for d in r.dependant.dependencies]
    assert deps[0] is route._started_at and deps.index(route._started_at) < deps.index(agent_auth.get_agent_context)


@pytest.mark.parametrize("raw", [
    json.dumps(body()).encode().replace(b'"Glow Serum 30ml"', b'"Glow \xff Serum"', 1),  # not UTF-8
    json.dumps(body()).encode("utf-16"),
    json.dumps(body()).replace('"market": "US"', '"market": "US", "market": "CA"', 1).encode(),
    json.dumps(body()).replace('"title": "Glow Serum 30ml"', '"title": "Glow Serum 30ml", "title": "x"', 1).encode(),
])
async def test_a_body_that_is_not_strict_utf8_json_or_repeats_a_key_is_400(client, agents, raw):
    res = await post(client, None, raw=raw)
    assert res.status_code == 400 and refusal(res) == {"error": "invalid_body", "fields": []}
    assert agents["made"] == []


async def test_an_unknown_member_is_reported_as_extra_and_locs_are_capped(client, agents):
    b = body()
    b["anchor"]["Sentinelword_" + "k" * 300] = 1
    b["candidates"][0]["colour"] = "red"
    res = await post(client, b)
    fields = refusal(res)["fields"]
    assert res.status_code == 400 and "Sentinelword" not in res.text and "colour" not in res.text
    assert {"loc": "anchor.<extra>", "type": "extra_forbidden"} in fields
    assert {"loc": "candidates.0.<extra>", "type": "extra_forbidden"} in fields
    assert all(len(seg) <= route.MAX_LOC_SEGMENT for f in fields for seg in f["loc"].split("."))


async def test_the_route_view_gives_the_scored_prompt(client, agents, tmp_path):
    b = body(anchor=listing(variant_title=None, brand=None, price=20.0,
                            image_url="https://store-a.invalid/cdn/shop/files/p.jpg?v=3"),
             candidates=[listing(host="store-b.invalid", price=22.5, image_url="", currency=None,
                                 url="https://x.myshopify.com/p?ref=Sentinelref")])
    views = route.pair_views(route.JudgeBody.model_validate(b))
    rows = [{**{k: v for k, v in x.items() if k in ts.SIDE_FIELDS}, "listing_key": k}
            for k, x in (("ka", b["anchor"]), ("kb", b["candidates"][0]))]
    pair = ts.TruthPair(pair_id=views[0]["pair_id"], a=ts._side(rows[0]), b=ts._side(rows[1]),
                        label="same", grade="silver", basis="barcode_clean", source="test")
    path = tmp_path / "t.jsonl"
    ts.write_jsonl(str(path), [ts.to_row(pair)])
    scored = ts.judge_view(ts.from_row(ts.read_jsonl(str(path))[0]))
    for role in lj.ROLES:
        got = rj.build_model_request(role, views[0], jg.DEFAULT_THINKING)
        assert got == jg.build_request(role, scored, jg.DEFAULT_THINKING)
        assert "Sentinelref" not in json.dumps(got) and "p.jpg?v=3" in json.dumps(got)  # ref goes, v stays


async def test_a_switched_off_partner_call_still_counts_quota_before_the_403(client, agents, monkeypatch):
    """Info, pinned: with the switch off a non-service key still runs get_agent_context (its quota
    count and its stats write) before the 403."""
    counted = []

    async def stats(agent_id, increment_requests=1, **_):
        counted.append(agent_id)

    monkeypatch.setattr(agent_auth, "update_agent_stats", stats)
    monkeypatch.setenv(rj.MODE_ENV, "off")
    res = await post(client, body(), key=PARTNER_KEY)
    assert res.status_code == 403 and counted == [PARTNER_AGENT]


def test_every_loc_segment_is_capped():
    class Fake:
        def errors(self, **_):
            return [{"loc": ("anchor", "k" * 500, 3), "type": "t" * 500},
                    {"loc": ("anchor", "Sentinelword" * 10), "type": "extra_forbidden"}]

    fields = route._invalid_fields(Fake())
    assert fields == [{"loc": "anchor." + "k" * route.MAX_LOC_SEGMENT + ".3", "type": "t" * route.MAX_LOC_SEGMENT},
                      {"loc": "anchor.<extra>", "type": "extra_forbidden"}]



# --- the platform read runs inside the deadline -----------------------------------------------

SCORED_CATALOG = dict(source="pivota_catalog", host="store-s.invalid", url="https://store-s.invalid/products/p",
                      image_url="https://cdn.shopify.com/s/files/1/p.jpg?v=123", product_id="pd-slow")


def _slow_lookup(monkeypatch, delay, reads):
    async def slow_fetch_all(sql, values):
        reads.append(1)
        await asyncio.sleep(delay)
        return [{"product_key": "pd-slow", "source_product_id": "x", "platform": "shopify"}]

    async def lookup(ids, **kw):
        assert "deadline" in kw  # the route passes its deadline down to the server-side bound
        return await REAL_LOOKUP(ids, fetch_all=slow_fetch_all)

    monkeypatch.setattr(rj, "lookup_stored_platforms", lookup)


async def test_a_slow_platform_read_is_cut_at_the_deadline_and_its_sides_refused(client, agents, monkeypatch, caplog):
    real = agent_auth.get_agent_by_key

    async def slowish(api_key, metrics_out=None):
        await asyncio.sleep(0.1)
        return await real(api_key, metrics_out)

    monkeypatch.setattr(agent_auth, "get_agent_by_key", slowish)
    reads = []
    _slow_lookup(monkeypatch, 5, reads)
    started = time.monotonic()
    with caplog.at_level(logging.INFO, logger=rj.logger.name):
        res = await asyncio.wait_for(post(client, body(deadline_ms=600, candidates=[listing(**SCORED_CATALOG),
                                                                                    listing(host="store-b.invalid")])), 5)
    elapsed = time.monotonic() - started
    assert elapsed <= 0.6 + rj.DEADLINE_MARGIN_MS / 1000  # the client's deadline plus the margin
    out = res.json()
    # the catalog side is refused; the read used the request's time, so the other pair has none left
    assert [r["reasons"] for r in out["results"]] == [["source_terms"], ["deadline"]] and reads == [1]
    msgs = [r.getMessage() for r in caplog.records if r.name in (rj.logger.name, route.logger.name)]
    line = json.loads([m for m in msgs if m.startswith("{")][0])
    assert line["platform_lookup"] == "platform_lookup_timeout"
    assert any(m.endswith("platform_lookup_timeout") for m in msgs if not m.startswith("{"))


async def test_no_time_left_skips_the_platform_read(client, agents, monkeypatch):
    real = agent_auth.get_agent_by_key

    async def slow(api_key, metrics_out=None):
        await asyncio.sleep(0.2)
        return await real(api_key, metrics_out)

    monkeypatch.setattr(agent_auth, "get_agent_by_key", slow)
    reads = []
    _slow_lookup(monkeypatch, 0, reads)
    res = await post(client, body(deadline_ms=200, candidates=[listing(**SCORED_CATALOG)]))
    assert res.json()["results"][0]["reasons"] == ["source_terms"] and reads == []


async def test_a_quick_platform_read_is_used_and_logged_ok(client, agents, monkeypatch, caplog):
    reads = []
    _slow_lookup(monkeypatch, 0, reads)
    with caplog.at_level(logging.INFO, logger=rj.logger.name):
        res = await post(client, body(candidates=[listing(**dict(SCORED_CATALOG, image_url="https://img.x.invalid/p.jpg"))]))
    assert res.json()["results"][0]["reasons"] == ["unknown:image"] and reads == [1]  # stored shopify decides
    line = json.loads([r.getMessage() for r in caplog.records if r.name == rj.logger.name][0])
    assert line["platform_lookup"] == "ok"


async def test_a_deadline_passed_by_a_hair_still_skips_the_read(client, agents, monkeypatch):
    """Inside the client grace (30 ms) but past the deadline: no read is started at all."""
    real = agent_auth.get_agent_by_key

    async def slow(api_key, metrics_out=None):
        await asyncio.sleep(0.126)  # two lookups: just past the 250 ms the deadline leaves
        return await real(api_key, metrics_out)

    monkeypatch.setattr(agent_auth, "get_agent_by_key", slow)
    reads = []
    _slow_lookup(monkeypatch, 0, reads)
    res = await post(client, body(deadline_ms=300, candidates=[listing(**SCORED_CATALOG)]))
    assert res.json()["results"][0]["reasons"] == ["source_terms"] and reads == []


# --- rules first (services/identity_rules_first.py) ------------------------------------------------------------------

async def test_rules_first_off_adds_nothing_to_the_answer(client, agents, monkeypatch):
    from services import identity_rules_first as rf
    monkeypatch.delenv(rf.MODE_ENV, raising=False)
    res = await post(client, body())
    assert res.status_code == 200 and "rules_first" not in res.json()


async def test_rules_first_only_answers_without_a_model_and_says_so(client, agents, monkeypatch):
    from services import identity_rules_first as rf
    monkeypatch.setenv(rf.MODE_ENV, "only")
    same = listing(brand="Brand Alpha", host="store-b.invalid")  # the anchor's own text: brand, title, no size change
    res = await post(client, body(candidates=[same, listing("Glow Serum 50ml", host="store-c.invalid")]))
    assert res.status_code == 200
    out = res.json()
    assert agents["matcher"].calls == [] and agents["sceptic"].calls == []
    assert out["rules_first"] == {"mode": "only", "settled_gtin": 0, "settled_text": 1, "unclear": 0, "settled_text_own_domain": 0, "settled_text_stated_brand": 1, "settled_gtin_cores_differ": 0}
    assert [r["verdict"] for r in out["results"]] == ["likely", "not_shown"]  # the 50ml pair: the size veto
    assert "rules:text" in out["results"][0]["reasons"]


async def test_rules_first_reads_the_bodys_gtins_and_no_agent_sees_them(client, agents, monkeypatch):
    from services import identity_rules_first as rf
    monkeypatch.setenv(rf.MODE_ENV, "shadow")
    a = listing(gtin="4006381333931")
    c = listing("Zq Other Words 30ml", host="store-b.invalid", gtin="04006381333931")
    res = await post(client, body(anchor=a, candidates=[c]))
    assert res.status_code == 200
    assert res.json()["rules_first"]["settled_gtin"] == 1
    assert agents["matcher"].calls  # shadow: the agents still read the pair
    assert "4006381333931" not in json.dumps(agents["matcher"].calls[0]["a"]) + json.dumps(agents["matcher"].calls[0]["b"])


# --- the grounding floor (services/identity_request_judge.py, IDENTITY_REQUEST_JUDGE_GROUNDING_FLOOR) ---------------

#: The gateway contract fixture: the answer THIS route gives for one request, under shadow and under on, written by the
#: test below and copied byte for byte into the gateway (tests/fixtures/, its sha pinned there). Only the members the
#: gateway reads are kept (mode, deadline_hit, results, grounding_floor), and each result's elapsed_ms is 0, so the file
#: changes only when the contract does. Regenerate with GROUNDING_FLOOR_FIXTURE_WRITE=1 and re-pin the gateway's copy.
FLOOR_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "identity_request_judge_grounding_floor.backend.json")


class FloorAgent:
    """The sceptic leaves the line unknown on candidate #2 (equal titles: an agent's doing, not the text's)."""

    def __init__(self, role):
        self.role, self.calls = role, []

    async def __call__(self, view, *, deadline, on_post=lambda: None):
        self.calls.append(view["pair_id"])
        on_post()
        out = ok_answer()
        if self.role == "sceptic" and view["pair_id"].endswith("#2"):
            out["fields"]["line"] = "unknown"
        return out


def floor_body():
    return body(request_id="zq-floor-1", candidates=[
        listing("Glow Serum 30 ml", host="store-b.invalid", price=22),                       # grounded: kept
        listing("Glow Radiance Night Serum Drops 30 ml", host="store-c.invalid", price=21),  # cores 0.4: cause_text
        listing("Glow Serum 30ml", host="store-d.invalid", price=20),                        # sceptic: cause_agent
        listing("Glow Serum 50ml", host="store-e.invalid"),                                   # the size veto
    ])


async def _floor_answer(client, monkeypatch, mode_):
    monkeypatch.setenv(rj.GROUNDING_FLOOR_ENV, mode_)
    monkeypatch.setattr(route, "_make_judge", lambda: rj.RequestJudge(
        FloorAgent("matcher"), FloorAgent("sceptic"), matcher_model="gemini-test-m", sceptic_model="gemini-test-s"))
    rj._reset_process_slots()
    res = await post(client, floor_body())
    assert res.status_code == 200
    out = res.json()
    return {"mode": out["mode"], "deadline_hit": out["deadline_hit"],
            "results": [{**r, "elapsed_ms": 0} for r in out["results"]],
            **({"grounding_floor": out["grounding_floor"]} if "grounding_floor" in out else {})}


async def test_the_floor_off_adds_nothing_to_the_answer(client, agents, monkeypatch):
    monkeypatch.delenv(rj.GROUNDING_FLOOR_ENV, raising=False)
    res = await post(client, body())
    assert res.status_code == 200 and "grounding_floor" not in res.json()


async def test_the_floor_answers_and_the_gateway_contract_fixture(client, monkeypatch, caplog):
    with caplog.at_level(logging.INFO, logger=rj.logger.name):
        got = {"shadow": await _floor_answer(client, monkeypatch, "shadow"), "on": await _floor_answer(client, monkeypatch, "on")}
    for mode_, token, verdict in (("shadow", "floor:would_drop", "likely"), ("on", "floor:ungrounded", "not_shown")):
        res = got[mode_]["results"]
        assert [r["verdict"] for r in res] == ["likely", verdict, verdict, "not_shown"]
        assert [token in r["reasons"] for r in res] == [False, True, True, False]
        assert res[1]["reasons"][0] == res[2]["reasons"][0] == token  # the first reason: evalExpect's not_shown:floor
        assert got[mode_]["grounding_floor"] == {
            "mode": mode_, "checked": 3, "would_drop": 2 if mode_ == "shadow" else 0,
            "dropped": 2 if mode_ == "on" else 0, "cause_text": 1, "cause_agent": 1}
    logged = [json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
    assert [x["grounding_floor"]["mode"] for x in logged if "grounding_floor" in x] == ["shadow", "on"]
    text = json.dumps(got, sort_keys=True, indent=1) + "\n"
    assert "Glow" not in text and "store-" not in text  # codes and counts only
    if os.environ.get("GROUNDING_FLOOR_FIXTURE_WRITE") == "1":
        with open(FLOOR_FIXTURE, "w") as f:
            f.write(text)
    with open(FLOOR_FIXTURE) as f:
        assert f.read() == text, "the answer changed: regenerate the fixture and re-pin the gateway's copy"
