"""The grounding floor on the request path (services/identity_request_judge.py, IDENTITY_REQUEST_JUDGE_GROUNDING_FLOOR).

Design: reports/grounding_floor_design_2026_12_10.md. Every runner test is the REAL producer into the REAL consumer: fake
agents answer, the real lj.judge (real _ground, real combine) makes the verdict, and the real RequestJudge.run applies
the no-image cap, the truncation cap and the floor. No test hand-builds a reasons list for the floor to read (the unit
tests of grounding_floor() itself excepted, and they say so). Each refusal case changes ONE thing from the passing base.
Synthetic data only: placeholder brands and .invalid hosts. No network, no model call."""

import asyncio

import pytest

from routes import identity_request_judge as route
from services import identity_live_judge as lj
from services import identity_request_judge as rj
from services import identity_rules_first as rf

ENV = rj.GROUNDING_FLOOR_ENV


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(rf.MODE_ENV, raising=False)
    for name in (rj.PROCESS_CONCURRENCY_ENV, rj.LANE_INTAKE_ENV, rj.CALL_BUDGET_ENV, rj.MAX_DEADLINE_ENV):
        monkeypatch.delenv(name, raising=False)
    rj._reset_process_slots()
    rj._reset_call_budget()
    yield
    rj._reset_process_slots()
    rj._reset_call_budget()


def side(title, host="store-a.invalid", brand="Brand Alpha", **kw):
    """A Shopify-shaped listing with a checkable price (so `unknown:price` never joins the reasons by accident)."""
    out = {"title": title, "host": host, "url": f"https://{host}/products/p",
           "image_url": f"https://{host}/cdn/shop/files/p.jpg", "price": 20.0, "currency": "USD", **kw}
    if brand is not None:
        out["brand"] = brand
    return out


TITLE = "Glow Serum 30ml"
SAME_LINE = "Glow Serum 30 ml"                         # cores overlap 1.0
UNDER = "Glow Radiance Night Serum Drops 30 ml"         # cores overlap 0.4: under LINE_OVERLAP_MIN
AT_MIN = "Glow Serum Velvet Edition 30ml"              # cores overlap exactly 0.5: grounded


def view(b_title=SAME_LINE, pid="p0", a=None, **b_kw):
    return {"pair_id": pid, "a": a or side(TITLE), "b": side(b_title, host="store-b.invalid", **b_kw)}


def answer(same=True, **fields):
    f = {"brand": "agree", "line": "agree", "size": "agree", "shade": "not_applicable", "form": "agree"}
    f.update(fields)
    return {"same": same, "fields": f, "cites": ["a.title", "b.title"]}


class Agent:
    """An async agent: `reply` for every pair, or reply(view) when callable. Records the pairs it was asked."""

    def __init__(self, reply=None, *, delay=0.0):
        self.reply, self.delay, self.calls = reply if reply is not None else answer(), delay, []

    async def __call__(self, v, *, deadline, on_post=lambda: None):
        self.calls.append(v["pair_id"])
        on_post()
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.reply(v) if callable(self.reply) else self.reply


def judge(m=None, s=None):
    return rj.RequestJudge(m or Agent(), s or Agent(), matcher_model="gemini-test-m", sceptic_model="gemini-test-s")


def run(views, m=None, s=None, deadline_ms=2000):
    return asyncio.run(asyncio.wait_for(judge(m, s).run(views, deadline_ms=deadline_ms), 3.0))


def vr(out, i=0):
    r = out["results"][i]
    return r["verdict"], r["reasons"]


def overlap(x, y):
    return lj._overlap(lj.normalise({"brand": "Brand Alpha", "title": x}), lj.normalise({"brand": "Brand Alpha", "title": y}))


def test_the_titles_sit_where_the_cases_need_them():
    assert overlap(TITLE, SAME_LINE) == 1.0
    assert overlap(TITLE, UNDER) < lj.LINE_OVERLAP_MIN == 0.5
    assert overlap(TITLE, AT_MIN) == lj.LINE_OVERLAP_MIN


# --- the switch -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [(None, "off"), ("", "off"), ("shadow", "shadow"), (" ON ", "on"), ("Shadow", "shadow"),
                                      ("true", "off"), ("only", "off"), ("off", "off"), ("1", "off")])
def test_the_switch_reads_off_for_anything_unknown(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv(ENV, raising=False)
    else:
        monkeypatch.setenv(ENV, raw)
    assert rj.grounding_floor_mode() == want


def test_the_switch_is_read_per_call(monkeypatch):
    monkeypatch.setenv(ENV, "on")
    j = judge()
    first = asyncio.run(j.run([view(UNDER)], deadline_ms=2000))
    monkeypatch.setenv(ENV, "off")
    rj._reset_process_slots()
    second = asyncio.run(j.run([view(UNDER)], deadline_ms=2000))
    assert vr(first)[0] == "not_shown" and vr(second)[0] == "likely"
    assert "grounding_floor" in first and "grounding_floor" not in second


@pytest.mark.parametrize("raw", [None, "garbage"])
def test_off_is_the_judge_as_before_and_adds_no_key(monkeypatch, raw):
    if raw is not None:
        monkeypatch.setenv(ENV, raw)
    out = run([view(SAME_LINE, "p0"), view(UNDER, "p1")])
    assert "grounding_floor" not in out
    assert vr(out, 0) == ("likely", ["unknown:image"])
    assert vr(out, 1) == ("likely", ["unknown:image", "unknown:line"])  # today's ungrounded likely, as it was
    assert not any(t.startswith("floor:") for r in out["results"] for t in r["reasons"])


# --- the passing base and the one-change cases ------------------------------------------------------------------------

@pytest.mark.parametrize("mode_", ["off", "shadow", "on"])
def test_the_base_pair_is_kept_in_every_mode(monkeypatch, mode_):
    monkeypatch.setenv(ENV, mode_)
    out = run([view()])
    assert vr(out) == ("likely", ["unknown:image"])
    if mode_ != "off":
        assert out["grounding_floor"] == {"mode": mode_, "checked": 1, "would_drop": 0, "dropped": 0,
                                          "cause_text": 0, "cause_agent": 0}


def test_cores_under_half_on_drops_and_keeps_the_cause(monkeypatch):
    monkeypatch.setenv(ENV, "on")
    out = run([view(UNDER)])
    verdict, reasons = vr(out)
    assert verdict == "not_shown"
    assert reasons == ["floor:ungrounded", "unknown:image", "unknown:line"]
    assert reasons[0].startswith("floor:")  # the gateway's evalExpect codes a not-shown seller by its FIRST reason
    assert out["results"][0]["fields"]["line"] == "unknown" and out["results"][0]["fields"]["brand"] == "agree"
    assert out["grounding_floor"] == {"mode": "on", "checked": 1, "would_drop": 0, "dropped": 1,
                                      "cause_text": 1, "cause_agent": 0}


def test_cores_under_half_shadow_keeps_the_verdict_and_says_it_would_drop(monkeypatch):
    monkeypatch.setenv(ENV, "shadow")
    out = run([view(UNDER)])
    assert vr(out) == ("likely", ["floor:would_drop", "unknown:image", "unknown:line"])
    assert out["grounding_floor"] == {"mode": "shadow", "checked": 1, "would_drop": 1, "dropped": 0,
                                      "cause_text": 1, "cause_agent": 0}


def test_cores_at_exactly_half_are_grounded(monkeypatch):
    monkeypatch.setenv(ENV, "on")
    out = run([view(AT_MIN)])
    assert vr(out) == ("likely", ["unknown:image"])


def test_an_agent_leaving_the_line_unknown_on_equal_titles_is_dropped_by_the_agent(monkeypatch):
    monkeypatch.setenv(ENV, "on")
    out = run([view(SAME_LINE)], s=Agent(answer(line="unknown")))
    assert vr(out) == ("not_shown", ["floor:ungrounded", "unknown:image", "unknown:line"])
    assert out["results"][0]["fields"]["line"] == "agree"
    assert out["grounding_floor"]["cause_agent"] == 1 and out["grounding_floor"]["cause_text"] == 0


def test_brand_absent_on_the_store_side_with_the_line_grounded_is_kept(monkeypatch):
    monkeypatch.setenv(ENV, "on")
    out = run([view(SAME_LINE, brand=None)])
    assert vr(out) == ("likely", ["unknown:brand", "unknown:image"])  # brand absent does not hurt


def test_brand_agree_on_both_sides_does_not_hold_an_ungrounded_line(monkeypatch):
    monkeypatch.setenv(ENV, "on")
    out = run([view(UNDER)])
    assert out["results"][0]["fields"]["brand"] == "agree" and "unknown:brand" not in vr(out)[1]
    assert vr(out)[0] == "not_shown"  # brand alone is not enough


def test_brand_absent_and_line_ungrounded_is_dropped(monkeypatch):
    monkeypatch.setenv(ENV, "on")
    out = run([view(UNDER, brand=None)])
    assert vr(out) == ("not_shown", ["floor:ungrounded", "unknown:brand", "unknown:image", "unknown:line"])


# --- what the floor never touches -------------------------------------------------------------------------------------

def _both(monkeypatch, views, **agents):
    monkeypatch.setenv(ENV, "off")
    off = run(views, **agents)
    rj._reset_process_slots()
    monkeypatch.setenv(ENV, "on")
    on = run(views, **agents)
    strip = lambda o: [{k: r[k] for k in ("verdict", "reasons", "fields", "grain")} for r in o["results"]]
    return off, on, strip(off) == strip(on)


def test_an_agent_different_is_untouched(monkeypatch):
    off, on, same = _both(monkeypatch, [view(UNDER)], m=Agent(answer(same=False)))
    assert same and vr(on)[0] == "not_shown" and "matcher:different" in vr(on)[1]
    assert on["grounding_floor"]["checked"] == 0


def test_a_veto_is_untouched(monkeypatch):
    off, on, same = _both(monkeypatch, [view("Glow Serum 50 ml")])
    assert same and "veto:size" in vr(on)[1] and on["grounding_floor"]["checked"] == 0


def test_source_terms_are_untouched(monkeypatch):
    plain = {"pair_id": "p0", "a": side(TITLE), "b": {"brand": "Brand Alpha", "title": UNDER, "host": "store-c.invalid",
                                                      "url": "https://store-c.invalid/p", "image_url": "https://img.store-c.invalid/p.jpg"}}
    off, on, same = _both(monkeypatch, [plain])
    assert same and vr(on) == ("not_shown", ["source_terms"])


def test_a_deadline_is_untouched(monkeypatch):
    monkeypatch.setenv(ENV, "on")
    out = run([view(UNDER)], m=Agent(delay=1.0), s=Agent(delay=1.0), deadline_ms=200)
    assert vr(out) == ("not_shown", ["deadline"]) and out["grounding_floor"]["checked"] == 0


def store_views(*cands):
    body = route.JudgeBody(request_id="zq-req-1", market="US", deadline_ms=2000,
                           anchor={"source": "shopify_global_catalog", "brand": "Zq Alpha", "title": "Glow Serum",
                                   "host": "zq-catalog.invalid", "url": "https://zq-catalog.invalid/products/p",
                                   "gtin": "4006381333931"},
                           candidates=list(cands))
    return route.pair_views(body)


def zq_store(title, host="zqalpha.invalid", **kw):
    return {"source": "shopify_door", "title": title, "host": host, "url": f"https://{host}/products/p", **kw}


@pytest.mark.parametrize("rf_mode", ["on", "only"])
def test_pairs_the_rules_settled_never_meet_the_floor(monkeypatch, rf_mode):
    monkeypatch.setenv(rf.MODE_ENV, rf_mode)
    monkeypatch.setenv(ENV, "on")
    m, s = Agent(), Agent()
    views = store_views(zq_store("Zq Alpha Glow Serum"),                                   # rules:text (own domain)
                        zq_store("Something Else Entirely", gtin="04006381333931"))         # rules:gtin, cores differ
    out = run(views, m=m, s=s)
    assert m.calls == [] and s.calls == []
    assert [r["verdict"] for r in out["results"]] == ["likely", "likely"]
    assert "rules:text" in vr(out, 0)[1] and "rules:gtin" in vr(out, 1)[1]
    assert not any(t.startswith("floor:") for r in out["results"] for t in r["reasons"])
    assert out["grounding_floor"]["checked"] == 0
    assert out["rules_first"]["settled_gtin_cores_differ"] == 1


def test_rules_first_shadow_floors_the_agents_on_a_settled_pair_and_counts_it(monkeypatch):
    monkeypatch.setenv(rf.MODE_ENV, "shadow")
    monkeypatch.setenv(ENV, "on")
    out = run(store_views(zq_store("Something Else Entirely", gtin="04006381333931")))
    assert vr(out)[0] == "not_shown" and "floor:ungrounded" in vr(out)[1]
    assert out["rules_first"]["agents_on_settled"] == {"confirmed": 0, "likely": 0, "not_shown": 1}


# --- partner anchors --------------------------------------------------------------------------------------------------

PARTNER = {"source": "partner_input", "brand": "Brand Alpha", "title": TITLE}


def partner_view(anchor=PARTNER, b_title=UNDER, pid="p0"):
    return rj.request_view(pid, anchor, side(b_title, host="store-b.invalid", price=20.0, currency="USD"),
                           sources={"a": "partner_input", "b": "shopify_door"})


def test_a_partner_anchor_is_floored_by_the_same_rule(monkeypatch):
    monkeypatch.setenv(ENV, "on")
    out = run([partner_view(), partner_view(b_title=SAME_LINE, pid="p1")])
    assert out["results"][0]["view_version"] == "pa2"
    assert vr(out, 0) == ("not_shown", ["floor:ungrounded", "unknown:image", "unknown:line", "unknown:price"])
    assert vr(out, 1) == ("likely", ["unknown:image", "unknown:price"])


def test_a_truncated_partner_pair_is_floored_the_same_way(monkeypatch):
    monkeypatch.setenv(ENV, "on")
    long = dict(PARTNER, title=TITLE + " " + "y" * 400)
    out = run([partner_view(anchor=long)])
    verdict, reasons = vr(out)
    assert verdict == "not_shown" and reasons[0] == "floor:ungrounded"
    assert {"partner_text_truncated", "unknown:line"} <= set(reasons)


# --- one request, many pairs ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("mode_,token", [("shadow", "floor:would_drop"), ("on", "floor:ungrounded")])
def test_the_summary_counts_equal_the_per_pair_tokens(monkeypatch, mode_, token):
    monkeypatch.setenv(ENV, mode_)

    def sceptic(v):  # leaves the line unknown on pair p3 only (equal titles)
        return answer(line="unknown") if v["pair_id"] == "p3" else answer()
    views = [view(SAME_LINE, "p0"), view(UNDER, "p1"), view("Glow Night Elixir 30 ml", "p2"), view(SAME_LINE, "p3"),
             view("Glow Serum 50 ml", "p4"), view(AT_MIN, "p5")]
    out = run(views, s=Agent(sceptic))
    tokens = [r for r in out["results"] if token in r["reasons"]]
    gf = out["grounding_floor"]
    assert len(tokens) == 3 == gf["would_drop"] + gf["dropped"] == gf["cause_text"] + gf["cause_agent"]
    assert (gf["cause_text"], gf["cause_agent"]) == (2, 1)
    assert gf["checked"] == 5  # every agent likely; the vetoed p4 never reached the agents
    assert gf["mode"] == mode_


# --- grounding_floor() itself (hand-built inputs, as a unit) ----------------------------------------------------------

def test_the_floor_function_looks_at_likely_only():
    assert rj.grounding_floor("on", "confirmed", ["unknown:line"]) == ("confirmed", ["unknown:line"], None)
    assert rj.grounding_floor("on", "not_shown", ["unknown:line"]) == ("not_shown", ["unknown:line"], None)
    assert rj.grounding_floor("off", "likely", ["unknown:line"]) == ("likely", ["unknown:line"], None)
    assert rj.grounding_floor("bogus", "likely", ["unknown:line"]) == ("likely", ["unknown:line"], None)
    assert rj.grounding_floor("on", "likely", ["unknown:brand", "unknown:image"]) == (
        "likely", ["unknown:brand", "unknown:image"], "kept")


# --- the answer, the log line and the gateway contract fixture --------------------------------------------------------

def test_the_log_line_carries_the_summary_and_no_text(monkeypatch, caplog):
    import json
    import logging
    monkeypatch.setenv(ENV, "shadow")
    out = run([view(UNDER)])
    with caplog.at_level(logging.INFO, logger=rj.logger.name):
        line = rj.log_call(request_id="zq-1", mode_="shadow", run=out, models={"m": "x"}, stages_ms={})
    assert line["grounding_floor"] == out["grounding_floor"]
    assert line["by_reason"]["floor:would_drop"] == 1
    assert "Radiance" not in json.dumps(line) and "store-b" not in json.dumps(line)
