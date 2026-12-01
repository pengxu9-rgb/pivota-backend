"""The ADR-033 S1 keys, in code, over the shared case file; and the pins that keep their copies together.

The case file (tests/fixtures/seller_admission_key_cases_v1.json) is shared by three copies of each key: the
Python functions here (services/seller_admission), their database copies in migration 303 (run over the same
file by tests/test_seller_admission_m1_postgres.py), and the gateway twin. A change to a key is a change to the
file, so its digest is pinned below: editing the file without updating CASES_SHA256 fails here, and the
gateway's copy of the digest fails there.

The public-suffix set, the generic second-level labels and the brand suffix tokens are each spelled twice in
this repository (the Python constant and migration 303's SQL), and once more in the gateway. Each is pinned
by a digest and compared with the migration's spelling, so none of them drifts silently.

No database: this file runs in the normal suite.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from services.brand_claim_service import _PUBLIC_SUFFIXES
from services.catalog_identity import _BRAND_SUFFIX_TOKENS
from services.seller_admission.brand_key import seller_brand_key
from services.seller_admission.constants import BACKMARK_CAP_ROWS
from services.deal_code_capture_writer import EXTRA_SHARED_HOSTS
from services.seller_admission.domain import SELLER_SUFFIXES, is_international_domain, seller_registrable_domain
from services.seller_identity import _GENERIC_SECOND_LEVEL_LABELS

_REPO = Path(__file__).resolve().parents[1]
CASES_PATH = _REPO / "tests" / "fixtures" / "seller_admission_key_cases_v1.json"
MIGRATION = _REPO / "db" / "migrations" / "303_seller_admissions.sql"
CASES = json.loads(CASES_PATH.read_text(encoding="utf-8"))

#: The file's digest. Change the file, read the diff, update this AND the gateway's copy, land them together.
CASES_SHA256 = "a15f5c821965b4b8021df4b96515754399f3e07b355e0d6fa124abe3f9d2dcfc"

#: sha256 of the sorted members joined by "\n". The same three digests are held by the gateway's twin.
PUBLIC_SUFFIXES_SHA256 = "c42763ae99fe0d5729324654b9fbce4a17bf3ff0a3877644513f23da2649ef4d"
SHARED_HOSTS_SHA256 = "73618533add1935d92ab76287090d905da81a17fac0009bef4dc2ceba02cd916"
GENERIC_SECOND_LEVEL_LABELS_SHA256 = "e93422572646acd5b31a34d11dcc2651073cee821990d7bbfa95110d52afc623"
BRAND_SUFFIX_TOKENS_SHA256 = "1fb952bd3aeaaecbb263512e1f02dd99e5822d5ebc69165e1e24577c83f914f0"

#: Every case the brief requires the file to hold. A case may be added; none of these may go.
REQUIRED_BRAND_CASES = {
    "latin_plain", "registered_sign", "trade_mark_sign", "parenthesised_r", "parenthesised_tm_mid",
    "suffix_inc", "suffix_chain", "suffix_alone_is_empty", "marks_alone_are_empty", "empty", "whitespace_alone",
    "not_a_string", "fullwidth_letters_and_parenthesised_r", "accent_kept", "accent_decomposed_composes",
    "german_sharp_s", "german_capital_sharp_s", "turkish_dotted_capital_i", "turkish_dotless_small_i",
    "greek_final_sigma", "greek_sigma_starting_a_word", "greek_final_sigma_two_words", "korean",
    "japanese_halfwidth_katakana", "chinese", "cyrillic_with_suffix",
}
REQUIRED_DOMAIN_CASES = {
    "bare", "upper_case", "trailing_dot", "www", "subdomain", "https_url_with_path_query_fragment",
    "url_with_userinfo_and_port", "host_with_port", "host_with_path", "not_a_scheme", "bracketed_host",
    "platform_tenant", "platform_tenant_subdomain", "curated_country_suffix", "curated_country_suffix_alone",
    "uncurated_country_domain", "uncurated_country_domain_deeper", "bare_tld", "empty", "not_a_string",
    "international_unicode", "international_upper_case", "international_punycode",
    # A public suffix alone, and IP literals, are refused (decided for P1 on 2026-11-29).
    "platform_suffix_alone", "platform_suffix_alone_www_url", "uncurated_suffix_alone", "ipv4",
    "ipv4_url_with_port_and_path", "numeric_last_label", "ipv6_bracketed_alone", "ipv6_bracketed_url_with_port",
    "ipv6_bare",
    # Shared hosting platforms are suffixes for this key; junk that is not its own key gives None.
    "shared_host_country_suffix", "shared_platform_tenant", "shared_platform_tenant_subdomain_url",
    "shared_platform_alone", "shared_platform_alone_www_url", "dot_slash_junk", "userinfo_then_whitespace_junk",
    "www_registrable_is_not_its_own_key",
}


def _digest(members) -> str:
    return hashlib.sha256("\n".join(sorted(members)).encode("utf-8")).hexdigest()


def _migration_set(label: str) -> set:
    """The quoted members (and chr(n) members) between `-- <label>:begin` and `-- <label>:end` in migration 303."""
    text = MIGRATION.read_text(encoding="utf-8")
    match = re.search(rf"-- {re.escape(label)}:begin[^\n]*\n(.*?)-- {re.escape(label)}:end", text, re.S)
    assert match, f"migration 303 has no `{label}` markers"
    body = match.group(1)
    members = set(re.findall(r"'([^']*)'", body))
    members |= {chr(int(n)) for n in re.findall(r"chr\((\d+)\)", body)}
    return members


# ── the cases ─────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("case", CASES["brand_keys"], ids=[c["name"] for c in CASES["brand_keys"]])
def test_brand_key_case(case):
    assert seller_brand_key(case["raw"]) == case["key"]


@pytest.mark.parametrize("case", CASES["brand_keys"], ids=[c["name"] for c in CASES["brand_keys"]])
def test_brand_key_is_idempotent(case):
    """Migration 303's CHECK holds a stored key to its own form, so a key must map to itself."""
    if case["key"] is not None:
        assert seller_brand_key(case["key"]) == case["key"]


@pytest.mark.parametrize("case", CASES["domains"], ids=[c["name"] for c in CASES["domains"]])
def test_domain_case(case):
    assert seller_registrable_domain(case["raw"]) == case["registrable"]
    assert is_international_domain(case["raw"]) is case["international"]


@pytest.mark.parametrize("case", CASES["domains"], ids=[c["name"] for c in CASES["domains"]])
def test_registrable_domain_is_idempotent(case):
    """Migration 303's CHECK holds selling_domain to seller_registrable_domain(selling_domain)."""
    if case["registrable"] is not None:
        assert seller_registrable_domain(case["registrable"]) == case["registrable"]


def test_no_public_suffix_is_a_registrable_domain():
    """Every curated suffix and every shared hosting platform, given alone, through www. and as a URL, yields None,
    and a registration under it is its own key: the sets are checked whole, not by the few cases in the file."""
    assert SELLER_SUFFIXES == set(_PUBLIC_SUFFIXES) | set(EXTRA_SHARED_HOSTS)
    for suffix in sorted(SELLER_SUFFIXES):
        for raw in (suffix, f"www.{suffix}", f"https://{suffix}/"):
            assert seller_registrable_domain(raw) is None, raw
        assert seller_registrable_domain(f"examplestore.{suffix}") == f"examplestore.{suffix}"


def test_lower_case_not_case_folding():
    """Amendment 3 item 7, stated on its own: the key is lower case, which keeps the letters casefold rewrites."""
    assert seller_brand_key("Alpha Straße") != "Alpha Straße".casefold()
    assert seller_brand_key("ΑΛΦΑΣ") == "αλφας"


def test_a_non_latin_brand_keeps_a_key():
    """The seller-type module's normaliser empties non-Latin names; this key must not."""
    from services.offer_seller_identity import normalize_brand as seller_type_normalize

    korean = next(c for c in CASES["brand_keys"] if c["name"] == "korean")
    assert seller_brand_key(korean["raw"]) == korean["key"]
    assert not seller_type_normalize(korean["raw"])  # the reason that module is not used


# ── the pins ──────────────────────────────────────────────────────────────────────────────────────────────


def test_case_file_digest_is_pinned():
    digest = hashlib.sha256(CASES_PATH.read_bytes()).hexdigest()
    assert digest == CASES_SHA256, (
        "seller_admission_key_cases_v1.json changed. Read the diff (it says which keys move), update "
        "CASES_SHA256 here AND the gateway twin's copy, and land both together."
    )


def test_case_file_holds_every_required_case_once():
    brand_names = [c["name"] for c in CASES["brand_keys"]]
    domain_names = [c["name"] for c in CASES["domains"]]
    assert len(set(brand_names)) == len(brand_names), "duplicate brand case names"
    assert len(set(domain_names)) == len(domain_names), "duplicate domain case names"
    assert REQUIRED_BRAND_CASES <= set(brand_names), sorted(REQUIRED_BRAND_CASES - set(brand_names))
    assert REQUIRED_DOMAIN_CASES <= set(domain_names), sorted(REQUIRED_DOMAIN_CASES - set(domain_names))
    assert CASES["version"] == 1


def test_shared_host_set_is_pinned_and_matches_the_migration():
    assert _digest(EXTRA_SHARED_HOSTS) == SHARED_HOSTS_SHA256, (
        "deal_code_capture_writer.EXTRA_SHARED_HOSTS changed: update migration 303's shared-host set (by a new "
        "migration that replaces seller_registrable_domain_step), the gateway twin, and this digest together"
    )
    assert _migration_set("shared-host set") == set(EXTRA_SHARED_HOSTS)
    # etld1's rule takes the last three labels under a two-label suffix, so every suffix must have two labels.
    assert all(len(host.split(".")) == 2 for host in SELLER_SUFFIXES)


def test_seller_ids_still_key_on_etld1_unchanged():
    """The shared-host suffixes are this key's only: seller_identity.etld1, which mints seller ids, is unchanged."""
    from services.seller_identity import etld1

    assert etld1("examplestore.mybigcommerce.com") == "mybigcommerce.com"
    assert seller_registrable_domain("examplestore.mybigcommerce.com") == "examplestore.mybigcommerce.com"


def test_public_suffix_set_is_pinned_and_matches_the_migration():
    assert _digest(_PUBLIC_SUFFIXES) == PUBLIC_SUFFIXES_SHA256, (
        "brand_claim_service._PUBLIC_SUFFIXES changed: update migration 303's copy (by a new migration that "
        "replaces seller_registrable_domain), the gateway twin, and this digest together"
    )
    assert _migration_set("public-suffix set") == set(_PUBLIC_SUFFIXES)


def test_generic_second_level_labels_are_pinned_and_match_the_migration():
    assert _digest(_GENERIC_SECOND_LEVEL_LABELS) == GENERIC_SECOND_LEVEL_LABELS_SHA256
    assert _migration_set("generic second-level labels set") == set(_GENERIC_SECOND_LEVEL_LABELS)


def test_brand_suffix_tokens_are_pinned_and_match_the_migration():
    stripped = {token.rstrip(".,") for token in _BRAND_SUFFIX_TOKENS}
    assert _digest(stripped) == BRAND_SUFFIX_TOKENS_SHA256
    assert _migration_set("brand suffix tokens set") == stripped


def test_the_backmark_cap_is_one_named_constant():
    """Amendment 3 item 2: the code holds the number once. Nothing else under the package or the route spells it."""
    assert BACKMARK_CAP_ROWS == 10_000
    spellings = re.compile(r"(?<![\w.])10_?000(?![\w.])")
    hits = []
    for path in [*(_REPO / "services" / "seller_admission").glob("*.py"), _REPO / "routes" / "admin_seller_exclusions.py"]:
        if path.name == "constants.py":
            continue
        if spellings.search(path.read_text(encoding="utf-8")):
            hits.append(path.name)
    assert hits == []


def test_the_length_guards_match_the_migration():
    from services.seller_admission import domain

    sql = MIGRATION.read_text(encoding="utf-8")
    assert (domain.MAX_EXTRACTED_HOST_CHARS, domain.MAX_HOST_CHARS) == (1024, 253)
    assert sql.count("IF length(v) > 1024 THEN") == 1 and sql.count("IF length(v) > 253 THEN") == 1
    assert sql.index("IF length(v) > 1024") < sql.index("v := regexp_replace(v, '^.*@', '')") < sql.index("IF length(v) > 253")
    assert "length(p_value)" not in sql, "the input itself is not capped: a long URL keeps its key"


def test_the_host_reduction_is_normalize_hosts_on_the_case_file():
    """seller_host spells out brand_claim_service.normalize_host's steps (to place the guards between them): the same
    host on every case-file input."""
    from services.brand_claim_service import normalize_host
    from services.seller_admission.domain import seller_host

    for case in CASES["domains"]:
        if isinstance(case["raw"], str):
            assert seller_host(case["raw"]) == (normalize_host(case["raw"].strip().rstrip(".")) or None), case["name"]


def test_the_length_guards_bound_the_work_and_keep_long_urls():
    import time

    host_253 = "x" * 249 + ".com"
    assert len(host_253) == 253 and seller_registrable_domain(host_253) == host_253
    assert seller_registrable_domain("x" * 250 + ".com") is None
    assert seller_registrable_domain("https://www." + host_253 + "/") == host_253, "'www.' comes off before it is measured"
    long_url = "https://www.examplestore.test/products/" + "p" * 500_000 + "?q=" + "@" * 1000
    assert seller_registrable_domain(long_url) == "examplestore.test", "a long URL with a short host keeps its key"
    assert seller_registrable_domain("https://" + "u" * 1100 + "@examplestore.test:443/") is None
    assert seller_registrable_domain("https://" + "u" * 900 + "@examplestore.test:443/") == "examplestore.test"
    start = time.perf_counter()
    for size in (64_000, 500_000, 5_000_000):
        assert seller_registrable_domain("a" * size + ".com") is None
        assert seller_registrable_domain("https://" + "a." * (size // 2) + "com/") is None
    assert time.perf_counter() - start < 5.0
