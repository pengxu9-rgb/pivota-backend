import pytest

import scripts.repair_missing_variant_offers as repair
from scripts.repair_missing_variant_offers import expected_target, validate_target
from tests.sandbox_test_addresses import PROD_DB_IP, STAGING_DB_IP

#: The repo is public: the real target is named by the job env only. RFC 5737 stand-ins here.
PROD_DB_NAME = "pivota_prod_standin"


def _target(monkeypatch, host, name):
    monkeypatch.setenv("EXPECTED_DB_PRIVATE_HOST", host)
    monkeypatch.setenv("EXPECTED_DB_NAME", name)


@pytest.fixture(autouse=True)
def _staging_target(monkeypatch):
    _target(monkeypatch, STAGING_DB_IP, "pivota")


@pytest.mark.parametrize(
    "env,url",
    [
        ("production", "postgresql://operator@192.0.2.3/pivota"),
        ("staging", "postgresql://operator@203.0.113.11/pivota"),
        ("staging", "postgresql://operator@192.0.2.3/production"),
        ("staging", "postgresql://operator@192.0.2.3/pivota?host="),
        ("staging", "postgresql://operator@192.0.2.3/pivota?options=-c+search_path=other"),
        ("staging", "postgresql://operator@192.0.2.03/pivota"),  # another spelling of the address
    ],
)
def test_refuses_other_environment_database_or_hidden_target_override(monkeypatch, env, url):
    monkeypatch.setenv("PIVOTA_ENV", env)
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(RuntimeError):
        validate_target()


def test_only_expected_staging_target_accepted(monkeypatch):
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    monkeypatch.setenv("DATABASE_URL", "postgresql://operator@192.0.2.3/pivota")
    validate_target()


def test_production_requires_explicit_environment_and_current_database(monkeypatch):
    _target(monkeypatch, PROD_DB_IP, PROD_DB_NAME)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.setenv("DATABASE_URL", f"postgresql://operator@{PROD_DB_IP}/{PROD_DB_NAME}")
    with pytest.raises(RuntimeError):
        validate_target()
    validate_target("production")
    monkeypatch.setenv("DATABASE_URL", f"postgresql://operator@{PROD_DB_IP}/pivota")
    with pytest.raises(RuntimeError):
        validate_target("production")


@pytest.mark.parametrize("host,name", [
    (None, "pivota"), ("", "pivota"), (STAGING_DB_IP, None), (STAGING_DB_IP, ""),
    ("192.0.2.03", "pivota"),     # not normalized text
    (" 192.0.2.3", "pivota"),     # no strip
    ("db.internal", "pivota"),    # a hostname resolves to anything
    ("8.8.8.8", "pivota"),        # a public address is no Cloud SQL private IP
    (STAGING_DB_IP, "pivota "),
])
def test_an_unset_or_malformed_target_refuses(monkeypatch, host, name):
    for key, value in (("EXPECTED_DB_PRIVATE_HOST", host), ("EXPECTED_DB_NAME", name)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    monkeypatch.setenv("DATABASE_URL", "postgresql://operator@192.0.2.3/pivota")
    with pytest.raises(RuntimeError, match="catalog_target_unset"):
        validate_target()
    with pytest.raises(RuntimeError, match="catalog_target_unset"):
        expected_target()


def test_an_unknown_environment_refuses(monkeypatch):
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    monkeypatch.setenv("DATABASE_URL", "postgresql://operator@192.0.2.3/pivota")
    with pytest.raises(RuntimeError, match="catalog_target_refused"):
        validate_target("sandbox")


def test_the_server_identity_is_compared_with_the_env_target():
    """run() and both sibling repair scripts compare inet_server_addr() / current_database() with
    expected_target(), so a DSN that reaches another server is refused after connecting too."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "scripts"
    for name in ("repair_missing_variant_offers.py", "repair_catalog_variant_prices.py",
                 "repair_invalid_catalog_offer_links.py"):
        src = (root / name).read_text(encoding="utf-8")
        assert "host(inet_server_addr())" in src and "!= expected_target()" in src.replace("!=expected_target()", "!= expected_target()"), name
    assert repair.ENVIRONMENTS == ("production", "staging")
