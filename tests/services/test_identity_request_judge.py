"""The request-path judge (services/identity_request_judge.py) and the offline runner's latency option.

Fake async agents and a fake httpx transport stand in for Vertex: no network, no model call.
Synthetic data only: placeholder brands and .invalid hosts, never a real store or product."""

import asyncio
import json
import logging
import os
import time

import httpx
import pytest

from scripts.ops import run_identity_judge_offline as cli
from services import identity_judge_gemini as jg
from services import identity_live_judge as lj
from services import identity_request_judge as rj
from services import identity_truth_set as ts

REPO = os.path.realpath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir))


def shop_side(title, host="store-a.invalid", **kw):
    return {"brand": "Brand Alpha", "title": title, "host": host, "url": f"https://{host}/products/p",
            "image_url": f"https://{host}/cdn/shop/files/p.jpg", **kw}


def plain_side(title, host="store-c.invalid", **kw):
    return {"brand": "Brand Alpha", "title": title, "host": host, "url": f"https://{host}/p",
            "image_url": f"https://img.{host}/p.jpg", **kw}


A = shop_side("Glow Serum 30ml", price=20, currency="USD")
B = shop_side("Glow Serum 30 ml", host="store-b.invalid", price=22, currency="USD")


def view(a=A, b=B, pid="p0"):
    return {"pair_id": pid, "a": a, "b": b}


def answer(same=True, **fields):
    f = {"brand": "agree", "line": "agree", "size": "agree", "shade": "not_applicable", "form": "agree"}
    f.update(fields)
    return {"same": same, "fields": f, "cites": ["a.title", "b.title"]}


class FakeAgent:
    """An async agent: answers after `delay` seconds, or raises `error`. Counts calls and the
    most pairs it had in flight at once."""

    def __init__(self, reply=None, *, delay=0.0, error=None, before=None):
        self.reply = answer() if reply is None else reply
        self.delay, self.error, self.before = delay, error, before
        self.calls, self.inflight, self.max_inflight = [], 0, 0

    async def __call__(self, v, *, deadline):
        self.calls.append(v["pair_id"])
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            if self.before:
                await self.before()
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.error:
                raise self.error
            return self.reply
        finally:
            self.inflight -= 1


def judge(matcher=None, sceptic=None, **kw):
    return rj.RequestJudge(matcher or FakeAgent(), sceptic or FakeAgent(),
                           matcher_model="gemini-test-m", sceptic_model="gemini-test-s", **kw)


async def run(j, views, deadline_ms=2000, guard_s=3.0):
    # the guard fails a test fast when a deadline guard is missing (the slow agents sleep longer)
    return await asyncio.wait_for(j.run(views, deadline_ms=deadline_ms), guard_s)


# --- configuration ----------------------------------------------------------------------------

def test_request_path_defaults_are_two_different_models_and_the_offline_default_is_unchanged(monkeypatch):
    monkeypatch.delenv(rj.MATCHER_MODEL_ENV, raising=False)
    monkeypatch.delenv(rj.SCEPTIC_MODEL_ENV, raising=False)
    assert rj.request_models() == ("gemini-4-hydrogen", "gemini-3.8-flash")
    assert (jg.DEFAULT_MATCHER_MODEL, jg.DEFAULT_SCEPTIC_MODEL) == ("gemini-4-hydrogen", "gemini-4-hydrogen")
    j = rj.RequestJudge.from_env()
    assert j.models == {"matcher": "gemini-4-hydrogen", "sceptic": "gemini-3.8-flash"}
    assert j.prompt_versions == lj.PROMPT_VERSIONS
    assert (j.matcher.model, j.sceptic.model) == ("gemini-4-hydrogen", "gemini-3.8-flash")


def test_models_are_overridable_by_env(monkeypatch):
    monkeypatch.setenv(rj.MATCHER_MODEL_ENV, "gemini-test-m")
    monkeypatch.setenv(rj.SCEPTIC_MODEL_ENV, " gemini-test-s ")
    assert rj.request_models() == ("gemini-test-m", "gemini-test-s")


@pytest.mark.parametrize("m,s", [("gemini-4-hydrogen", "gemini-4-hydrogen"), ("gemini-3.8-flash", None)])
def test_equal_models_are_refused(monkeypatch, m, s):
    monkeypatch.setenv(rj.MATCHER_MODEL_ENV, m)
    if s is None:
        monkeypatch.delenv(rj.SCEPTIC_MODEL_ENV, raising=False)  # the default sceptic is gemini-3.8-flash
    else:
        monkeypatch.setenv(rj.SCEPTIC_MODEL_ENV, s)
    with pytest.raises(rj.JudgeMisconfigured):
        rj.request_models()
    with pytest.raises(rj.JudgeMisconfigured):
        rj.RequestJudge.from_env()


def test_the_runner_refuses_equal_or_non_gemini_models():
    with pytest.raises(rj.JudgeMisconfigured):
        rj.RequestJudge(FakeAgent(), FakeAgent(), matcher_model="gemini-x", sceptic_model="gemini-x")
    with pytest.raises(rj.JudgeMisconfigured):
        rj.RequestJudge(FakeAgent(), FakeAgent(), matcher_model="other-x", sceptic_model="gemini-x")
    with pytest.raises(rj.JudgeMisconfigured):
        rj.RequestJudge.from_env(matcher_model="gemini-y", sceptic_model="gemini-y")


@pytest.mark.parametrize("raw,expected", [(None, "off"), ("", "off"), ("off", "off"), ("bogus", "off"),
                                          ("1", "off"), ("shadow", "shadow"), (" On ", "on")])
def test_mode_is_read_per_call(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(rj.MODE_ENV, raising=False)
    else:
        monkeypatch.setenv(rj.MODE_ENV, raw)
    assert rj.mode() == expected


@pytest.mark.parametrize("raw,expected", [(None, 8), ("3", 3), ("0", 1), ("99", 8), ("x", 8)])
def test_concurrency_env_is_clamped(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(rj.CONCURRENCY_ENV, raising=False)
    else:
        monkeypatch.setenv(rj.CONCURRENCY_ENV, raw)
    assert rj.concurrency() == expected


def test_the_deadline_is_capped_by_the_server():
    assert rj.effective_deadline_ms(800) == 800
    assert rj.effective_deadline_ms(10 ** 6) == rj.MAX_DEADLINE_MS == 2500
    assert rj.effective_deadline_ms(-5) == 0


# --- the runner -------------------------------------------------------------------------------

async def test_a_clean_pair_is_confirmed_at_variant_grain():
    m, s = FakeAgent(), FakeAgent()
    out = await run(judge(m, s), [view()])
    r = out["results"][0]
    assert (r["index"], r["verdict"], r["reasons"], r["grain"]) == (0, "confirmed", [], "variant")
    assert r["fields"] == {"brand": "agree", "line": "agree", "size": "agree", "shade": "not_applicable",
                           "form": "agree", "price": "agree"}
    assert isinstance(r["elapsed_ms"], int) and out["deadline_hit"] is False and out["calls"] == 2
    assert m.calls == s.calls == ["p0"]
    assert set(out["stages_ms"]) == {"rules_ms", "agents_ms", "total_ms"}


async def test_a_size_unknown_on_one_side_is_likely_at_family_grain():
    out = await run(judge(), [view(b=shop_side("Glow Serum", host="store-b.invalid", price=22, currency="USD"))])
    r = out["results"][0]
    assert (r["verdict"], r["grain"], r["fields"]["size"]) == ("likely", "family", "unknown")


async def test_a_vetoed_pair_makes_no_model_call():
    m, s = FakeAgent(), FakeAgent()
    out = await run(judge(m, s), [view(b=shop_side("Glow Serum 50ml", host="store-b.invalid")), view(pid="p1")])
    assert out["results"][0]["verdict"] == "not_shown"
    assert out["results"][0]["reasons"] == ["veto:size"]
    assert out["results"][1]["verdict"] == "confirmed"
    assert m.calls == s.calls == ["p1"] and out["calls"] == 2


async def test_a_pair_that_is_not_two_shopify_listings_is_refused_before_any_call():
    m, s = FakeAgent(), FakeAgent()
    out = await run(judge(m, s), [view(b=plain_side("Glow Serum 30ml")), view(a=plain_side("Glow Serum 30ml"))])
    assert [r["reasons"] for r in out["results"]] == [["source_terms"], ["source_terms"]]
    assert {r["verdict"] for r in out["results"]} == {"not_shown"}
    assert m.calls == s.calls == [] and out["calls"] == 0


async def test_a_veto_that_cannot_run_is_not_shown():
    m = FakeAgent()
    out = await run(judge(m), [{"pair_id": "p0", "a": "not a side", "b": B}])
    assert (out["results"][0]["verdict"], out["results"][0]["reasons"]) == ("not_shown", ["veto:error"])
    assert m.calls == []


async def test_matcher_and_sceptic_run_in_parallel():
    started = {"matcher": asyncio.Event(), "sceptic": asyncio.Event()}

    def meet(me, other):
        async def before():
            started[me].set()
            await asyncio.wait_for(started[other].wait(), 1.0)  # times out when the roles run one by one
        return before

    m, s = FakeAgent(before=meet("matcher", "sceptic")), FakeAgent(before=meet("sceptic", "matcher"))
    out = await run(judge(m, s), [view()])
    assert out["results"][0]["verdict"] == "confirmed"


async def test_pairs_run_under_the_semaphore():
    m = FakeAgent(delay=0.05)
    out = await run(judge(m, max_concurrency=2), [view(pid=f"p{i}") for i in range(6)])
    assert [r["verdict"] for r in out["results"]] == ["confirmed"] * 6
    assert m.max_inflight == 2


async def test_pairs_run_concurrently_up_to_the_cap():
    m = FakeAgent(delay=0.05)
    await run(judge(m), [view(pid=f"p{i}") for i in range(8)])
    assert m.max_inflight == 8


async def test_pairs_unfinished_at_the_deadline_are_not_shown():
    slow, fast = FakeAgent(delay=10), FakeAgent()

    class ByPair:
        async def __call__(self, v, *, deadline):
            return await (slow if v["pair_id"] == "slow" else fast)(v, deadline=deadline)

    started = time.monotonic()
    out = await run(judge(ByPair(), ByPair()), [view(pid="fast"), view(pid="slow")], deadline_ms=150)
    assert time.monotonic() - started < 1.5
    assert out["results"][0]["verdict"] == "confirmed"
    assert (out["results"][1]["verdict"], out["results"][1]["reasons"]) == ("not_shown", ["deadline"])
    assert out["deadline_hit"] is True and out["results"][1]["elapsed_ms"] >= 100


async def test_the_server_cap_bounds_a_long_client_deadline(monkeypatch):
    monkeypatch.setattr(rj, "MAX_DEADLINE_MS", 150)
    out = await run(judge(FakeAgent(delay=10)), [view()], deadline_ms=10 ** 6)
    assert out["results"][0]["reasons"] == ["deadline"] and out["deadline_hit"] is True


async def test_pairs_waiting_on_the_semaphore_at_the_deadline_are_not_shown():
    m = FakeAgent(delay=0.3)
    out = await run(judge(m, max_concurrency=1), [view(pid=f"p{i}") for i in range(3)], deadline_ms=450)
    assert [r["verdict"] for r in out["results"]] == ["confirmed", "not_shown", "not_shown"]
    assert m.calls == ["p0", "p1"]  # p2 never got a slot


async def test_an_agent_error_is_not_shown_with_a_stable_reason():
    out = await run(judge(FakeAgent(error=rj.AgentHTTPError("http 503")), FakeAgent(reply={"same": "yes"})), [view()])
    r = out["results"][0]
    assert r["verdict"] == "not_shown"
    assert r["reasons"] == ["matcher:error:AgentHTTPError", "sceptic:dropped"]  # never the free text


async def test_an_agent_timeout_is_a_deadline():
    out = await run(judge(FakeAgent(error=rj.AgentTimeout("timeout"))), [view()])
    assert out["results"][0]["reasons"] == ["deadline"] and out["deadline_hit"] is True


async def test_a_disagreeing_sceptic_holds_the_pair():
    out = await run(judge(sceptic=FakeAgent(reply=answer(same=False, size="differ"))), [view()])
    assert out["results"][0]["verdict"] == "not_shown"
    assert "sceptic:different" in out["results"][0]["reasons"]


# --- the async agent, through the real transport function on a fake httpx transport ----------

def model_reply(text, *, model):
    return {"modelVersion": model, "candidates": [
        {"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": text}]}}]}


@pytest.fixture()
def transport(monkeypatch):
    """vertex_post_async on an httpx.MockTransport: every POST is answered by `state["reply"]`."""
    from services import vertex_gemini

    async def headers(api_key=None):
        return {"Content-Type": "application/json"}

    monkeypatch.setattr(vertex_gemini, "auth_headers", headers)
    monkeypatch.setattr(vertex_gemini, "generate_content_url", lambda m, **_: f"https://model.invalid/{m}")
    state = {"calls": [], "reply": None}

    def handler(request):
        state["calls"].append(json.loads(request.content))
        return state["reply"](request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def post(model, request, timeout_s):
        return await rj.vertex_post_async(model, request, timeout_s, client=client)

    state["post"] = post
    return state


def agent(transport, role="matcher", model="gemini-test-m"):
    return rj.AsyncGeminiAgent(role, model, post=transport["post"])


async def test_the_agent_sends_the_offline_request_and_parses_the_answer(transport):
    transport["reply"] = lambda r: httpx.Response(200, json=model_reply(json.dumps(answer()), model="gemini-test-m"))
    got = await agent(transport)(view(), deadline=time.monotonic() + 2)
    assert got == answer()
    assert transport["calls"] == [jg.build_request("matcher", view(), jg.DEFAULT_THINKING)]


@pytest.mark.parametrize("status", [429, 500, 503, 400])
async def test_the_agent_never_retries_an_http_error(transport, status):
    transport["reply"] = lambda r: httpx.Response(status, json={})
    with pytest.raises(rj.AgentHTTPError):
        await agent(transport)(view(), deadline=time.monotonic() + 2)
    assert len(transport["calls"]) == 1


async def test_the_agent_never_retries_a_timeout(transport):
    def boom(request):
        raise httpx.ReadTimeout("slow", request=request)

    transport["reply"] = boom
    with pytest.raises(rj.AgentTimeout):
        await agent(transport)(view(), deadline=time.monotonic() + 2)
    assert len(transport["calls"]) == 1


async def test_a_reply_from_another_model_is_an_error(transport):
    transport["reply"] = lambda r: httpx.Response(200, json=model_reply(json.dumps(answer()), model="gemini-other"))
    with pytest.raises(lj.AnswerError, match="another model"):
        await agent(transport)(view(), deadline=time.monotonic() + 2)


async def test_an_unparseable_reply_is_an_error(transport):
    transport["reply"] = lambda r: httpx.Response(200, json=model_reply("same: yes", model="gemini-test-m"))
    with pytest.raises(lj.AnswerError):
        await agent(transport)(view(), deadline=time.monotonic() + 2)


async def test_the_agent_refuses_a_non_shopify_pair_before_any_call(transport):
    transport["reply"] = lambda r: httpx.Response(200, json=model_reply(json.dumps(answer()), model="gemini-test-m"))
    with pytest.raises(jg.SourceNotAllowed):
        await agent(transport)(view(b=plain_side("Glow Serum 30ml")), deadline=time.monotonic() + 2)
    assert transport["calls"] == []


async def test_the_call_timeout_is_the_time_left():
    seen = []

    async def post(model, request, timeout_s):
        seen.append(timeout_s)
        return model_reply(json.dumps(answer()), model=model)

    a = rj.AsyncGeminiAgent("sceptic", "gemini-test-s", post=post, clock=lambda: 100.0)
    await a(view(), deadline=100.4)
    assert seen == [pytest.approx(0.4)]
    with pytest.raises(rj.AgentTimeout):
        await a(view(), deadline=99.0)
    assert len(seen) == 1


async def test_a_post_slower_than_the_deadline_is_cut():
    async def post(model, request, timeout_s):
        await asyncio.sleep(5)

    started = time.monotonic()
    with pytest.raises(rj.AgentTimeout):
        await rj.AsyncGeminiAgent("matcher", "gemini-test-m", post=post)(view(), deadline=time.monotonic() + 0.1)
    assert time.monotonic() - started < 1


async def test_the_runner_with_real_agents_makes_one_call_per_role_on_a_5xx(transport):
    transport["reply"] = lambda r: httpx.Response(503, json={})
    j = rj.RequestJudge.from_env(post=transport["post"], matcher_model="gemini-test-m", sceptic_model="gemini-test-s")
    out = await run(j, [view()])
    assert out["results"][0]["reasons"] == ["matcher:error:AgentHTTPError", "sceptic:error:AgentHTTPError"]
    assert len(transport["calls"]) == 2


# --- the log line -----------------------------------------------------------------------------

async def test_the_log_line_holds_counts_and_ids_never_listing_text(caplog):
    secret = shop_side("Sentinelword Serum 30ml", host="sentinelhost.invalid", price=31.17, currency="USD",
                       variant_title="Sentinelvariant")
    j = judge()
    out = await run(j, [view(a=secret, b=dict(secret, host="other.invalid")),
                        view(a=secret, b=shop_side("Sentinelword Serum 50ml", host="o2.invalid"))])
    with caplog.at_level(logging.INFO, logger=rj.logger.name):
        line = rj.log_call(request_id="req-1", mode_="shadow", run=out, models=j.models,
                           stages_ms={"parse_ms": 1, **out["stages_ms"]})
    records = [r for r in caplog.records if r.name == rj.logger.name]
    assert len(records) == 1
    msg = records[0].getMessage()
    assert json.loads(msg) == line
    for text in ("Sentinelword", "sentinelhost", "Sentinelvariant", "31.17", "https://", "cdn/shop"):
        assert text not in msg
    assert line["event"] == "identity_request_judge" and line["request_id"] == "req-1"
    assert line["by_verdict"] == {"confirmed": 1, "likely": 0, "not_shown": 1}
    assert line["by_reason"] == {"veto:size": 1}
    assert line["models"] == {"matcher": "gemini-test-m", "sceptic": "gemini-test-s"}
    assert line["deadline_hit"] is False and set(line["stages_ms"]) == {"parse_ms", "rules_ms", "agents_ms",
                                                                         "total_ms"}


def test_percentile_is_nearest_rank():
    assert rj.percentile([], 50) is None
    assert rj.percentile([5], 95) == 5
    assert rj.percentile(list(range(1, 101)), 50) == 50
    assert rj.percentile(list(range(1, 101)), 95) == 95
    assert rj.percentile([30, 10, 20], 50) == 20
    with pytest.raises(ValueError):
        rj.percentile([1], 0)


# --- the offline runner's latency option (fake agents; never Vertex) -------------------------

def _truth(tmp_path, n_same=3):
    pairs = [ts.TruthPair(pair_id=f"tsp_same{i}", a={"listing_key": f"a{i}", **A}, b={"listing_key": f"b{i}", **B},
                          label="same", grade="silver", basis="barcode_clean", source="test") for i in range(n_same)]
    pairs += [
        ts.TruthPair(pair_id="tsp_diff", a={"listing_key": "k3", **shop_side("Glow Serum Mini 30ml")},
                     b={"listing_key": "k4", **shop_side("Glow Serum 30ml", host="store-b.invalid")},
                     label="different", grade="silver", basis="barcode_collision", source="test"),
        ts.TruthPair(pair_id="tsp_plain", a={"listing_key": "k5", **plain_side("Glow Serum 30ml")},
                     b={"listing_key": "k6", **plain_side("Glow Serum 30ml", host="store-d.invalid")},
                     label="same", grade="gold", basis="tier3_collapse", source="test"),
    ]
    path = tmp_path / "truth.jsonl"
    ts.write_jsonl(str(path), (ts.to_row(p) for p in pairs), repo_root=REPO)
    return path


def test_latency_runs_the_truth_set_through_the_request_runner(tmp_path, capsys):
    m, s = FakeAgent(delay=0.01), FakeAgent(delay=0.01)
    out = tmp_path / "lat.jsonl"
    rc = cli.main(["latency", "--truth", str(_truth(tmp_path)), "--out", str(out), "--batch", "2",
                   "--deadline-ms", "1000"], request_judge=judge(m, s, max_concurrency=2))
    printed = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert printed["left_out_by_source"] == 1 and printed["written"] == 4 and printed["batches"] == 2
    assert printed["models"] == {"matcher": "gemini-test-m", "sceptic": "gemini-test-s"}
    assert printed["deadline_ms"] == 1000 and printed["concurrency"] == 2
    assert printed["pair_ms"]["n"] == 4 and printed["pair_ms"]["p50"] is not None
    assert printed["pair_ms"]["p95"] >= printed["pair_ms"]["p50"]
    assert printed["batch_ms"]["n"] == 2 and printed["deadline_hit_batches"] == 0
    rows = ts.read_jsonl(str(out))
    assert {r["pair_id"]: r["verdict"] for r in rows} == {
        "tsp_same0": "confirmed", "tsp_same1": "confirmed", "tsp_same2": "confirmed", "tsp_diff": "not_shown"}
    assert all(isinstance(r["elapsed_ms"], int) for r in rows)
    assert set(rows[0]) == {"pair_id", "batch", "verdict", "reasons", "grain", "elapsed_ms", "batch_deadline_hit"}
    assert sorted(m.calls) == ["tsp_same0", "tsp_same1", "tsp_same2"]  # the vetoed pair made no call
    assert printed["score"]["by_grade"]["silver"]["wrong_confirmed"] == 0


def test_latency_records_deadline_cuts(tmp_path, capsys):
    rc = cli.main(["latency", "--truth", str(_truth(tmp_path, 1)), "--out", str(tmp_path / "l.jsonl"),
                   "--deadline-ms", "100"], request_judge=judge(FakeAgent(delay=5)))
    printed = json.loads(capsys.readouterr().out)
    assert rc == 0 and printed["deadline_hit_batches"] == 1 and printed["reasons"]["deadline"] == 1


@pytest.mark.parametrize("extra", [["--batch", "9"], ["--batch", "0"], ["--deadline-ms", "0"],
                                   ["--concurrency", "0"], ["--max-pairs", "0"]])
def test_latency_refuses_bad_options(tmp_path, capsys, extra):
    rc = cli.main(["latency", "--truth", str(_truth(tmp_path)), "--out", str(tmp_path / "l.jsonl"), *extra],
                  request_judge=judge())
    assert rc == 2 and json.loads(capsys.readouterr().out)["judge_offline"] == "refused"


def test_latency_refuses_a_repo_path_before_any_call(tmp_path, capsys):
    m = FakeAgent()
    rc = cli.main(["latency", "--truth", str(_truth(tmp_path)), "--out", os.path.join(REPO, "lat.jsonl")],
                  request_judge=judge(m))
    assert rc == 2 and m.calls == []
    assert not os.path.exists(os.path.join(REPO, "lat.jsonl"))
    capsys.readouterr()


def test_latency_refuses_equal_models(tmp_path, capsys):
    rc = cli.main(["latency", "--truth", str(_truth(tmp_path)), "--out", str(tmp_path / "l.jsonl"),
                   "--matcher-model", "gemini-z", "--sceptic-model", "gemini-z"])
    assert rc == 2 and "different" in json.loads(capsys.readouterr().out)["error"]
