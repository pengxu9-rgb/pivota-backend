"""RULES FIRST (services/identity_rules_first.py) and its use in the request-path judge.

Every view is built by the route's own producer (routes/identity_request_judge.pair_views from a JudgeBody), in the
shapes the gateway sends: a partner's line (partner_input: brand, title, variant title) or a Shopify catalog listing as
the anchor, Shopify door listings (no brand field, read on staging 2026-12-08) as the candidates. Fake async agents
stand in for the models: no network, no model call. Synthetic data only: placeholder brands and .invalid hosts."""

import asyncio

import pytest

from routes import identity_request_judge as route
from services import identity_judge_gemini as jg
from services import identity_live_judge as lj
from services import identity_request_judge as rj
from services import identity_rules_first as rf

# A GS1-valid GTIN-13 and the same barcode as GTIN-14; another valid one; an invalid check digit.
GTIN13 = "4006381333931"
GTIN14_SAME = "04006381333931"
GTIN_OTHER = "5901234123457"
GTIN_BAD = "4006381333932"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv(rf.MODE_ENV, raising=False)
    for name in (rj.PROCESS_CONCURRENCY_ENV, rj.LANE_INTAKE_ENV, rj.CALL_BUDGET_ENV, rj.MAX_DEADLINE_ENV):
        monkeypatch.delenv(name, raising=False)
    rj._reset_process_slots()
    rj._reset_call_budget()
    yield
    rj._reset_process_slots()
    rj._reset_call_budget()


def anchor(title="Glow Serum 30ml", brand="Zq Alpha", **kw):
    """A partner's own line, as the gateway sends it (pass 7's shape)."""
    return {"source": "partner_input", "brand": brand, "title": title, **kw}


def catalog_anchor(title="Glow Serum 30ml", brand="Zq Alpha", host="zq-catalog.invalid", **kw):
    """A Shopify Global Catalog listing as the anchor (it may carry a gtin)."""
    return {"source": "shopify_global_catalog", "brand": brand, "title": title, "host": host,
            "url": f"https://{host}/products/p", **kw}


def store(title="Zq Alpha Glow Serum 30 ml", host="zqalpha.invalid", **kw):
    """A Shopify door listing: no brand field, a host and a link."""
    return {"source": "shopify_door", "title": title, "host": host, "url": f"https://{host}/products/p",
            "price": 20.0, "currency": "USD", **kw}


def views(a, *cands, rid="zq-req-1"):
    body = route.JudgeBody(request_id=rid, market="US", deadline_ms=2000, anchor=a, candidates=list(cands))
    return route.pair_views(body)


def v(a=None, b=None):
    return views(anchor() if a is None else a, store() if b is None else b)[0]


def settle(a=None, b=None):
    return rf.settle(rj.rules_view(v(a, b)))


# --- the switch -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [(None, "off"), ("", "off"), ("shadow", "shadow"), (" ON ", "on"), ("Only", "only"),
                                      ("true", "off"), ("yes", "off"), ("off", "off")])
def test_mode(monkeypatch, raw, want):
    if raw is not None:
        monkeypatch.setenv(rf.MODE_ENV, raw)
    assert rf.mode() == want


# --- settle: the gtin rule ---------------------------------------------------------------------------------------------

def test_equal_valid_gtins_settle_as_gtin_even_when_the_text_differs():
    assert settle(catalog_anchor("Glow Serum", gtin=GTIN13), store("Something Else Entirely", gtin=GTIN14_SAME)) == "gtin"


def test_different_gtins_do_not_settle_by_gtin():
    assert settle(catalog_anchor("Glow Serum", gtin=GTIN13), store("Something Else Entirely", gtin=GTIN_OTHER)) is None


def test_an_invalid_gtin_never_settles():
    assert settle(catalog_anchor("Glow Serum", gtin=GTIN_BAD), store("Something Else Entirely", gtin=GTIN_BAD)) is None


def test_a_gtin_on_one_side_only_falls_to_the_text_rule():
    assert settle(catalog_anchor(gtin=GTIN13), store()) == "text"
    assert settle(catalog_anchor("Glow Serum", gtin=GTIN13), store("Something Else Entirely")) is None


def test_a_partners_gtin_is_never_read_not_even_by_the_rules():
    assert settle(anchor("Glow Serum", gtin=GTIN13), store("Something Else Entirely", gtin=GTIN14_SAME)) is None
    assert "gtins" not in v(anchor("Glow Serum", gtin=GTIN13), store("Something Else Entirely"))


def test_the_gtins_ride_beside_the_sides_and_never_reach_an_agent():
    view = v(catalog_anchor("Glow Serum", gtin=GTIN13), store("Something Else Entirely", gtin=GTIN14_SAME))
    assert view["gtins"] == {"a": GTIN13, "b": GTIN14_SAME}
    assert "gtin" not in view["a"] and "gtin" not in view["b"]
    sent = str(jg.build_request("matcher", rj.model_view(view), "low"))
    assert GTIN13 not in sent and GTIN14_SAME not in sent


# --- settle: the text rule ---------------------------------------------------------------------------------------------

def test_both_brands_stated_and_every_field_equal_settles_as_text():
    assert settle(anchor(), store(brand="Zq Alpha", host="zq-retailer.invalid")) == "text"


def test_the_stores_own_domain_reads_as_the_anchors_brand():
    assert settle(anchor(), store(host="zqalpha.invalid")) == "text"
    assert settle(anchor(), store(host="www.zqalpha.invalid")) == "text"


def test_the_own_domain_reading_works_from_either_side():
    assert settle(store(), catalog_anchor(host="zq-retailer.invalid")) == "text"


def test_a_retailers_host_leaves_the_brand_unknown_and_the_pair_unclear():
    assert settle(anchor(), store(host="zq-retailer.invalid")) is None


def test_a_label_with_a_hyphen_reads_as_the_brand_but_extra_digits_do_not():
    assert settle(anchor(brand="Zq Alpha"), store(host="zq-alpha.invalid")) == "text"
    assert settle(anchor(brand="Zq 4 Alpha", title="Glow Serum"), store("Zq 4 Alpha Glow Serum", host="zq-4-alpha.invalid")) == "text"
    assert settle(anchor(brand="Zq Alpha"), store(host="zqalpha2.invalid")) is None
    assert settle(anchor(brand="Zq Alpha 2", title="Glow Serum"), store("Zq Alpha 2 Glow Serum", host="zqalpha.invalid")) is None


def test_a_store_named_after_one_brand_selling_another_never_reads_as_the_other():
    # the anchor is Beta's: Alpha's store is not Beta's own domain
    assert settle(anchor(brand="Zq Beta"), store("Zq Beta Glow Serum 30 ml", host="zqalpha.invalid")) is None
    # the anchor is Alpha's, the store is Alpha's, but it lists a Beta product: its title does not name Alpha
    assert settle(anchor(brand="Zq Alpha"), store("Zq Beta Glow Serum 30 ml", host="zqalpha.invalid")) is None
    # ... nor when the listing names no brand at all: the own-domain reading needs the store's title to name the brand
    assert settle(anchor(brand="Zq Alpha"), store("Glow Serum 30 ml", host="zqalpha.invalid")) is None


def test_the_brand_in_the_title_may_sit_anywhere_and_in_the_variant_title():
    assert settle(anchor(title="Glow Serum"), store("Glow Serum by Zq Alpha", host="zqalpha.invalid")) == "text"
    assert settle(anchor(title="Glow Serum"), store("Glow Serum", variant_title="Zq Alpha", host="zqalpha.invalid")) == "text"


def test_a_shade_named_on_one_side_only_is_unclear_and_the_same_shade_on_both_settles():
    # both shades named and unequal is the shade veto (identity_live_judge.vetoes); one side only reaches the rules
    assert settle(anchor("Glow Lip Oil (Zq Rosy)"), store("Zq Alpha Glow Lip Oil")) is None
    assert settle(anchor("Glow Lip Oil"), store("Zq Alpha Glow Lip Oil - Zq Rosy")) is None
    assert settle(anchor("Glow Lip Oil (Zq Rosy)"), store("Zq Alpha Glow Lip Oil - Zq Rosy")) == "text"


def test_a_host_that_only_contains_the_brand_is_not_the_brand():
    assert settle(anchor(), store(host="zqalphaoutlet.invalid")) is None


def test_the_own_domain_reading_never_overrides_a_stated_brand():
    # the store states another brand: the reading does not apply (and the brand veto ends such a pair before this)
    assert settle(anchor(), store(brand="Zq Beta", host="zqalpha.invalid")) is None


def test_no_brand_on_either_side_never_settles():
    assert settle(anchor(brand=None, title="Zq Alpha Glow Serum 30ml"), store(host="zq-retailer.invalid")) is None
    assert settle(anchor(brand=None, title="Zq Alpha Glow Serum 30ml"), store(host="zqalpha.invalid")) is None


def test_extra_words_on_one_side_are_not_the_same_line():
    assert settle(anchor("Lines Kit"), store("Zq Alpha Lines Kit Expansion Pack")) is None


def test_the_line_words_must_be_in_the_same_order():
    assert settle(anchor("Serum Glow 30ml"), store("Zq Alpha Glow Serum 30ml")) is None


def test_a_size_on_one_side_only_is_unclear():
    assert settle(anchor("Glow Serum"), store("Zq Alpha Glow Serum 30 ml")) is None


def test_a_size_on_neither_side_settles():
    assert settle(anchor("Glow Serum"), store("Zq Alpha Glow Serum")) == "text"


def test_a_form_word_on_one_side_only_is_unclear():
    assert settle(anchor("Glow Serum 30ml"), store("Zq Alpha Glow Serum Refill 30 ml")) is None


def test_a_variant_title_counts_as_text():
    assert settle(anchor("Lip Oil", variant_title="Zq Rosy"), store("Zq Alpha Lip Oil", variant_title="Zq Rosy")) == "text"
    assert settle(anchor("Lip Oil", variant_title="Zq Rosy"), store("Zq Alpha Lip Oil", variant_title="Zq Plum")) is None


def test_a_view_without_two_sides_settles_nothing():
    assert rf.settle({"pair_id": "x", "a": anchor()}) is None
    assert rf.settle({"pair_id": "x", "a": "text", "b": store()}) is None


# --- in the judge ------------------------------------------------------------------------------------------------------

class FakeAgent:
    def __init__(self, same=True):
        self.calls = []
        self.reply = {"same": same, "fields": {"brand": "agree", "line": "agree", "size": "agree",
                                               "shade": "not_applicable", "form": "agree"}, "cites": ["a.title"]}

    async def __call__(self, view, *, deadline, on_post=lambda: None):
        self.calls.append(view["pair_id"])
        on_post()
        return self.reply


def judge(m=None, s=None):
    return rj.RequestJudge(m or FakeAgent(), s or FakeAgent(), matcher_model="gemini-test-m", sceptic_model="gemini-test-s")


def run(j, views):
    return asyncio.run(asyncio.wait_for(j.run(views, deadline_ms=2000), 3.0))


SETTLES, UNCLEAR = views(anchor(), store(), store(host="zq-retailer.invalid"))
S, U = SETTLES["pair_id"], UNCLEAR["pair_id"]
VETOED = views(anchor(), store(brand="Zq Beta", host="zq-retailer.invalid"), rid="zq-req-2")[0]


def test_off_is_the_judge_as_before(monkeypatch):
    m, s = FakeAgent(), FakeAgent()
    out = run(judge(m, s), [SETTLES, UNCLEAR])
    assert "rules_first" not in out
    assert m.calls == [S, U] and s.calls == [S, U]
    monkeypatch.setenv(rf.MODE_ENV, "garbage")
    m2, s2 = FakeAgent(), FakeAgent()
    out2 = run(judge(m2, s2), [SETTLES, UNCLEAR])
    assert "rules_first" not in out2 and m2.calls == [S, U]
    strip = lambda o: [{k: r[k] for k in ("verdict", "reasons", "fields", "grain")} for r in o["results"]]
    assert strip(out) == strip(out2)


def test_on_finishes_a_settled_pair_without_a_model_call(monkeypatch):
    monkeypatch.setenv(rf.MODE_ENV, "on")
    m, s = FakeAgent(), FakeAgent()
    out = run(judge(m, s), [SETTLES, UNCLEAR])
    assert m.calls == [U] and s.calls == [U]
    first = out["results"][0]
    assert first["verdict"] == "likely"  # no image is read on this path: likely at most
    assert first["reasons"] == ["rules:text", "unknown:image", "unknown:price"]
    assert out["rules_first"] == {"mode": "on", "settled_gtin": 0, "settled_text": 1, "unclear": 1, "settled_text_own_domain": 1, "settled_text_stated_brand": 0, "settled_gtin_cores_differ": 0}
    assert out["calls"] == 2


def test_on_with_checkable_prices_does_not_say_price_unknown(monkeypatch):
    monkeypatch.setenv(rf.MODE_ENV, "on")
    priced = v(catalog_anchor(price=20, currency="USD"), store(price=21.0, currency="USD"))
    out = run(judge(), [priced])
    assert out["results"][0]["reasons"] == ["rules:text", "unknown:image"]


def test_a_gtin_settle_says_so(monkeypatch):
    monkeypatch.setenv(rf.MODE_ENV, "on")
    out = run(judge(), [v(catalog_anchor("Glow Serum", gtin=GTIN13), store("Something Else Entirely", gtin=GTIN14_SAME))])
    assert "rules:gtin" in out["results"][0]["reasons"]
    assert out["rules_first"]["settled_gtin"] == 1 and out["calls"] == 0


def test_only_makes_no_model_call_at_all(monkeypatch):
    monkeypatch.setenv(rf.MODE_ENV, "only")
    m, s = FakeAgent(), FakeAgent()
    out = run(judge(m, s), [SETTLES, UNCLEAR])
    assert m.calls == [] and s.calls == [] and out["calls"] == 0
    assert [r["verdict"] for r in out["results"]] == ["likely", "not_shown"]
    assert out["results"][1]["reasons"] == ["rules:unclear"]
    assert out["rules_first"] == {"mode": "only", "settled_gtin": 0, "settled_text": 1, "unclear": 1, "settled_text_own_domain": 1, "settled_text_stated_brand": 0, "settled_gtin_cores_differ": 0}


def test_shadow_sends_every_pair_to_the_agents_and_counts_what_they_said(monkeypatch):
    monkeypatch.setenv(rf.MODE_ENV, "shadow")
    m, s = FakeAgent(same=False), FakeAgent()
    out = run(judge(m, s), [SETTLES, UNCLEAR])
    assert m.calls == [S, U]
    assert [r["verdict"] for r in out["results"]] == ["not_shown", "not_shown"]  # the agents' word, as before
    assert not any(t.startswith("rules:") for r in out["results"] for t in r["reasons"])
    assert out["rules_first"] == {"mode": "shadow", "settled_gtin": 0, "settled_text": 1, "unclear": 1, "settled_text_own_domain": 1, "settled_text_stated_brand": 0, "settled_gtin_cores_differ": 0,
                                  "agents_on_settled": {"confirmed": 0, "likely": 0, "not_shown": 1}}


def test_a_vetoed_pair_stays_vetoed_and_is_not_counted(monkeypatch):
    monkeypatch.setenv(rf.MODE_ENV, "only")
    out = run(judge(), [VETOED])
    assert out["results"][0]["verdict"] == "not_shown"
    assert "veto:brand" in out["results"][0]["reasons"]
    assert out["rules_first"] == {"mode": "only", "settled_gtin": 0, "settled_text": 0, "unclear": 0, "settled_text_own_domain": 0, "settled_text_stated_brand": 0, "settled_gtin_cores_differ": 0}


def test_a_settle_that_raises_leaves_the_pair_unclear(monkeypatch):
    monkeypatch.setenv(rf.MODE_ENV, "on")

    def boom(_view):
        raise RuntimeError("zq")
    monkeypatch.setattr(rf, "explain", boom)
    m, s = FakeAgent(), FakeAgent()
    out = run(judge(m, s), [SETTLES])
    assert m.calls == [S]
    assert out["rules_first"]["unclear"] == 1


def test_a_partner_anchor_is_read_from_its_allow_listed_text(monkeypatch):
    monkeypatch.setenv(rf.MODE_ENV, "only")
    partner = v()
    assert partner["sources"] == {"a": rj.PARTNER_SOURCE, "b": "shopify_door"}
    out = run(judge(), [partner])
    assert out["results"][0]["verdict"] == "likely" and out["rules_first"]["settled_text"] == 1


def test_the_log_line_carries_the_counts_and_no_text(monkeypatch):
    monkeypatch.setenv(rf.MODE_ENV, "only")
    out = run(judge(), [SETTLES, UNCLEAR])
    line = rj.log_call(request_id="r1", mode_="shadow", run=out, models={}, stages_ms={})
    assert line["rules_first"] == {"mode": "only", "settled_gtin": 0, "settled_text": 1, "unclear": 1, "settled_text_own_domain": 1, "settled_text_stated_brand": 0, "settled_gtin_cores_differ": 0}
    assert line["by_reason"]["rules:unclear"] == 1
    text = str(line)
    assert "Glow" not in text and "zqalpha" not in text


def test_the_log_line_has_no_rules_first_when_off():
    out = run(judge(), [SETTLES])
    assert "rules_first" not in rj.log_call(request_id="r1", mode_="shadow", run=out, models={}, stages_ms={})


def test_the_vetoes_and_the_agents_grounding_never_see_the_own_domain_reading():
    a, b = lj.normalise(anchor()), lj.normalise(store())
    assert b.brand == ""  # the store side as the vetoes and _ground read it


# --- which reading settled the pair (the counts only) -------------------------------------------------------------

def test_explain_says_own_domain_only_when_that_reading_settled_the_pair():
    assert rf.explain(rj.rules_view(v())) == ("text", {"own_domain": True})
    stated = v(b=store(brand="Zq Alpha", host="zq-retailer.invalid"))
    assert rf.explain(rj.rules_view(stated)) == ("text", {"own_domain": False})
    # the store's own domain AND a stated brand: the stated brand is read, the domain reading never runs
    assert rf.explain(rj.rules_view(v(b=store(brand="Zq Alpha")))) == ("text", {"own_domain": False})
    assert rf.explain(rj.rules_view(v(b=store(host="zq-retailer.invalid")))) == (None, {})


def test_explain_says_when_a_barcode_settled_a_pair_whose_cores_differ():
    differ = v(catalog_anchor("Glow Serum", gtin=GTIN13), store("Something Else Entirely", gtin=GTIN14_SAME))
    assert rf.explain(rj.rules_view(differ)) == ("gtin", {"cores_differ": True})
    agree = v(catalog_anchor(gtin=GTIN13), store(gtin=GTIN14_SAME))
    assert rf.explain(rj.rules_view(agree)) == ("gtin", {"cores_differ": False})


def test_the_counts_split_each_settle_by_its_reading(monkeypatch):
    monkeypatch.setenv(rf.MODE_ENV, "only")
    pairs = views(catalog_anchor(gtin=GTIN13),
                  store(),                                                       # own domain
                  store(brand="Zq Alpha", host="zq-retailer.invalid"),           # stated brand
                  store("Something Else Entirely", host="zq-other.invalid", gtin=GTIN14_SAME),  # gtin, cores differ
                  store(host="zq-retailer.invalid", gtin=GTIN14_SAME),           # gtin, cores agree
                  store(host="zq-retailer.invalid"))                             # unclear
    out = run(judge(), pairs)
    assert out["rules_first"] == {"mode": "only", "settled_gtin": 2, "settled_text": 2, "unclear": 1,
                                  "settled_text_own_domain": 1, "settled_text_stated_brand": 1,
                                  "settled_gtin_cores_differ": 1}
