"""The age limit on a product's store proof: 7 days everywhere, longer only in the partner sandbox."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services import shopify_variant_identity as svi

ENV = svi.CART_PROOF_MAX_AGE_ENV
WEEK = timedelta(days=7)
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
PAGE = "https://shop.example/products/lip-ink"


@pytest.fixture(autouse=True)
def fresh_cache():
    svi._resolved_cart_proof_max_age.cache_clear()
    yield
    svi._resolved_cart_proof_max_age.cache_clear()


def trusted(age, **changes):
    proof = {"source": "products_js_v1", "product_js_url": PAGE + ".js", "checked_at": (NOW - age).isoformat(), **changes}
    return svi._cart_proof_fetch_is_trusted(proof, product_urls=[PAGE], shop_domain="shop.example", now=NOW)


def test_the_default_is_7_days_everywhere():
    assert svi.CART_PROOF_MAX_AGE == WEEK
    for env in ({}, {"PIVOTA_ENV": "production"}, {"PIVOTA_ENV": "sandbox"}, {"PIVOTA_ENV": "sandbox", ENV: "  "}):
        assert svi.effective_cart_proof_max_age(env) == WEEK, env


@pytest.mark.parametrize("pivota_env", ["production", "staging", "", "Sandboxed", "development", None])
def test_the_setting_is_ignored_outside_the_sandbox(pivota_env, caplog):
    env = {ENV: "8760", **({"PIVOTA_ENV": pivota_env} if pivota_env is not None else {})}
    with caplog.at_level("WARNING", logger=svi.logger.name):
        assert svi.effective_cart_proof_max_age(env) == svi.effective_cart_proof_max_age(env) == WEEK
    assert len([r for r in caplog.records if "outside the sandbox" in r.getMessage()]) == 1


@pytest.mark.parametrize("raw,hours", [("168", 168), (" 720 ", 720), ("8760", 8760)])
def test_the_sandbox_value_applies(raw, hours):
    assert svi.effective_cart_proof_max_age({"PIVOTA_ENV": "sandbox", ENV: raw}) == timedelta(hours=hours)


@pytest.mark.parametrize("raw", ["0", "1", "167", "8761", "99999", "100000", "-720", "+720", "720h", "720.0", "1e3",
                                 "\u0667\u0662\u0660"])
def test_a_bad_sandbox_value_falls_back_to_7_days(raw, caplog):
    with caplog.at_level("WARNING", logger=svi.logger.name):
        assert svi.effective_cart_proof_max_age({"PIVOTA_ENV": "sandbox", ENV: raw}) == WEEK
    assert [r for r in caplog.records if "is not a whole number of hours" in r.getMessage()]


def test_an_unreadable_platform_env_is_not_the_sandbox(monkeypatch):
    import config.platform

    def boom(env=None):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(config.platform, "is_sandbox", boom)
    assert svi.effective_cart_proof_max_age({"PIVOTA_ENV": "sandbox", ENV: "8760"}) == WEEK


def test_the_verifier_applies_the_window_and_every_other_rule_still_refuses(monkeypatch):
    monkeypatch.setenv(ENV, "8760")
    monkeypatch.setenv("PIVOTA_ENV", "production")
    assert trusted(WEEK) and not trusted(WEEK + timedelta(seconds=1))
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    old = timedelta(days=300)
    assert trusted(old) and trusted(timedelta(days=365)) and not trusted(timedelta(days=365, seconds=1))
    assert not trusted(timedelta(seconds=-1))  # from the future
    assert not trusted(old, source="other")
    assert not trusted(old, product_js_url="https://other.example/products/lip-ink.js")
    assert not trusted(old, checked_at="2026-12-01T00:00:00")  # no timezone


def test_only_the_sandbox_web_and_worker_profiles_set_it():
    root = Path(__file__).resolve().parents[1] / "infra" / "gcp"
    holders = sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                     if p.is_file() and p.suffix in (".yaml", ".yml", ".sh", ".env") and ENV in p.read_text())
    assert holders == ["sandbox/env/web.yaml", "sandbox/env/worker.yaml"]
    for name in holders:
        assert f'\n{ENV}: "8760"\n' in (root / name).read_text()
