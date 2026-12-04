"""The ADR-033 S1 keys, in code, over the shared case file; and the pins that keep their copies together.

The case file (tests/fixtures/seller_admission_key_cases_v1.json) is shared by three copies of each key: the
Python functions here (services/seller_admission), their database copies in migration 303 (run over the same
file by tests/test_seller_admission_m1_postgres.py), and the gateway twin. A change to a key is a change to the
file, so its digest is pinned below: editing the file without updating CASES_SHA256 fails here, and the
gateway's test pins its OWN copy of the file, so a difference between the two repositories shows only when the
new file is copied over.

The public-suffix set, the generic second-level labels and the brand suffix tokens are each spelled twice in
this repository (the Python constant and migration 303's SQL), and once more in the gateway. Each is pinned
by a digest and compared with the migration's spelling, so none of them drifts silently.

No database: this file runs in the normal suite.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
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

#: The file's digest. Change the file, read the diff, update this, then copy the file and the digest to the gateway.
CASES_SHA256 = "2165914ccadb231dccc30494ca963d5bc3b18fc741b28665cd8346b78a7e26fa"

#: sha256 of the sorted members joined by "\n". The gateway's twin holds the same four.
PUBLIC_SUFFIXES_SHA256 = "c42763ae99fe0d5729324654b9fbce4a17bf3ff0a3877644513f23da2649ef4d"
SHARED_HOSTS_SHA256 = "73618533add1935d92ab76287090d905da81a17fac0009bef4dc2ceba02cd916"
GENERIC_SECOND_LEVEL_LABELS_SHA256 = "e93422572646acd5b31a34d11dcc2651073cee821990d7bbfa95110d52afc623"
BRAND_SUFFIX_TOKENS_SHA256 = "1fb952bd3aeaaecbb263512e1f02dd99e5822d5ebc69165e1e24577c83f914f0"

#: services/seller_admission/version_dependent_code_points_v1.json. The gateway pins the same file by the same digest.
VERSION_DEPENDENT_SHA256 = "34655e94079bce664f963dc9ba52b6f11039c1e4d3e5daa626cd8b9bc3e74797"

#: Every case the brief requires the file to hold. A case may be added; none of these may go.
REQUIRED_BRAND_CASES = {
    "latin_plain", "registered_sign", "trade_mark_sign", "parenthesised_r", "parenthesised_tm_mid",
    "suffix_inc", "suffix_chain", "suffix_alone_is_empty", "marks_alone_are_empty", "empty", "whitespace_alone",
    "not_a_string", "fullwidth_letters_and_parenthesised_r", "accent_kept", "accent_decomposed_composes",
    "german_sharp_s", "german_capital_sharp_s", "turkish_dotted_capital_i", "turkish_dotless_small_i",
    "greek_final_sigma", "greek_sigma_starting_a_word", "greek_final_sigma_two_words", "korean",
    "japanese_halfwidth_katakana", "chinese", "cyrillic_with_suffix",
    # Key rule B1.
    "latin_upper", "whitespace_runs_and_edges", "no_break_space", "ideographic_space", "trade_mark_sign_mid_word",
    "ligature", "suffix_company_llc_corp", "suffix_only_at_the_end", "greek_sigma_before_punctuation_and_a_letter",
    "greek_dialytika_tonos_recomposes", "asterisk_with_suffix_keys_to_the_wildcard",
    "fullwidth_asterisk_keys_to_the_wildcard", "greek_small_sigma_kept", "blank_braille_at_end",
    "blank_braille_inside", "blank_braille_both_ends", "blank_braille_first", "hangul_filler_both_ends",
    "hangul_filler_first", "halfwidth_filler_inside", "halfwidth_filler_both_ends", "halfwidth_filler_first",
    "blanks_only", "blank_before_a_suffix", "hangul_filler_between_jamo", "registered_sign_between_spaces",
    "registered_sign_after_a_capital_sigma", "registered_sign_before_a_capital_sigma",
    "registered_sign_before_a_combining_mark", "reserved_ignorable_fff0_at_end", "reserved_ignorable_fff0_inside",
    "reserved_ignorable_fff8_at_end", "reserved_ignorable_fff8_inside", "object_replacement_at_end",
    "object_replacement_inside", "shorthand_format_control_at_end", "shorthand_format_control_inside",
    "musical_format_control_at_end", "musical_format_control_inside", "reserved_ignorable_e01f0_at_end",
    "reserved_ignorable_e01f0_inside", "reserved_ignorable_e0fff_at_end", "reserved_ignorable_e0fff_inside",
    "replacement_character_kept", "co_comma_inc", "visible_punctuation_beside_a_suffix_kept", "dotted_suffix_kept",
    "many_inner_spaces",
    "ten_turns", "fifty_turns", "a_thousand_turns", "comma_no_space_chain", "suffix_word_inside_kept",
    "suffix_letters_inside_a_word_kept", "inner_comma_no_space_kept", "dots_between", "long_s",
    "tag_inside", "tag_at_end", "tag_first", "variation_supplement_inside", "variation_supplement_at_end",
    "between_tags_and_selectors_removed", "tags_only", "invisible_and_spaces_only", "control_characters_only",
    "invisible_and_suffixes_only", "suffixes_only", "suffixes_only_with_commas", "commas_and_invisible_only",
    "comma_inc", "comma_inc_comma_ltd", "space_comma_inc", "space_comma_space_inc", "inc_space_comma",
    "trailing_commas", "comma_no_space_inc", "comma_co_dot_comma_ltd", "inner_comma_kept",
    "inner_comma_kept_with_suffix", "only_commas", "only_punctuation", "only_dots", "comma_then_suffix_alone",
    "suffix_then_comma_alone",
    "zero_width_space_inside", "zero_width_joiner", "zero_width_non_joiner", "byte_order_mark", "soft_hyphen",
    "word_joiner", "direction_marks", "variation_selector", "combining_grapheme_joiner", "hangul_filler",
    "control_character", "c1_control_character", "newline_is_a_space", "tab_is_a_space", "next_line_is_a_space",
    "invisible_then_suffix", "invisible_only", "invisible_inside_the_suffix",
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
    # Key rules D1 to D4.
    "surrounding_space", "upper_case_url", "url_query_without_path", "scheme_without_slashes",
    "alphanumeric_last_label_kept", "international_protocol_relative", "international_backslashes",
    "international_backslash_scheme", "international_leading_control", "international_protocol_relative_subdomain",
    "international_dot_before_port", "international_query", "international_no_host",
    "not_international_inside_a_label", "hex_ipv4", "hex_ipv4_other", "hex_ipv4_short", "hex_ipv4_empty",
    "hex_ipv4_upper", "octal_ipv4", "hex_like_label_kept", "not_hex_last_label", "empty_label", "empty_label_other",
    "only_a_suffix_and_a_dot", "empty_label_after_www", "empty_label_before_a_country_suffix",
    "empty_label_left_of_the_key", "leading_dot", "second_trim_takes_control_characters",
    "second_trim_takes_whitespace", "escape_trimmed", "delete_not_trimmed", "protocol_relative_cut_at_query",
    "protocol_relative_cut_at_fragment", "tilde_in_host", "scheme_with_digits_plus_dot_dash",
    "scheme_starting_with_a_digit", "scheme_with_a_space", "no_scheme_before_the_slashes", "tab_inside_a_url",
    "line_break_inside_a_url", "tab_inside_a_host", "last_at_sign_decides", "next_line_trimmed",
    "ideographic_space_trimmed", "hair_space_trimmed",
    "bracket_in_url_subdomain", "closing_bracket_in_url_subdomain", "bracket_in_protocol_relative_subdomain",
    "bracket_in_subdomain_no_scheme",
    "scheme_with_a_question_mark_then_userinfo", "scheme_starting_with_a_digit_then_userinfo",
    "international_tab_inside", "not_international_in_the_query",
    "long_s",
    "backslash_path", "backslash_path_no_scheme", "backslash_authority", "backslash_then_userinfo",
    "slash_then_userinfo", "backslash_protocol_relative", "double_backslash_start", "query_no_scheme",
    "fragment_no_scheme", "query_then_userinfo", "protocol_relative", "three_slashes", "one_slash",
    "one_slash_scheme", "no_slash_scheme", "dot_before_port", "dot_before_path", "dots_before_port", "space_in_host",
    "space_before_path", "comma_list", "percent_encoded", "quoted", "angle_brackets", "semicolon",
    "zero_width_in_host", "byte_order_mark", "soft_hyphen_in_host", "fullwidth_letter", "fullwidth_dot",
    "ideographic_full_stop", "circled_letter", "dotted_capital_i", "dotless_small_i", "kelvin_sign_lowers_to_k",
    "non_ascii_subdomain_only", "leading_control_character", "control_character_inside",
    "slash_lookalike_in_subdomain", "url_in_query_no_scheme", "underscore_kept",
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
        "deal_code_capture_writer.EXTRA_SHARED_HOSTS changed. Migration 303's functions are never replaced: while 303 is "
        "applied nowhere, change it, the gateway twin and this digest together; after that a key change is a new "
        "function name and a new CHECK, with the stored records looked at first"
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
        "brand_claim_service._PUBLIC_SUFFIXES changed. Migration 303's functions are never replaced: while 303 is "
        "applied nowhere, change it, the gateway twin and this digest together; after that a key change is a new "
        "function name and a new CHECK, with the stored records looked at first"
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


def test_the_invisible_characters_are_one_list_in_every_copy():
    """Code points, not a Unicode category: the same list in Python, in the migration and in the shared case file."""
    from services.seller_admission.brand_key import INVISIBLE_CODE_POINTS

    assert [[f"{a:04X}", f"{b:04X}"] for a, b in INVISIBLE_CODE_POINTS] == CASES["invisible_code_points"]
    members = {chr(cp) for a, b in INVISIBLE_CODE_POINTS for cp in range(a, b + 1)}
    assert _migration_set("invisible set") == {ch for ch in members if ord(ch) < 0x10000}
    ranges = re.findall(r"chr\((\d+)\) \|\| '-' \|\| chr\((\d+)\)", MIGRATION.read_text(encoding="utf-8").split(
        "invisible ranges:begin", 1)[1].split("invisible ranges:end", 1)[0])
    assert {chr(cp) for a, b in ranges for cp in range(int(a), int(b) + 1)} == {ch for ch in members if ord(ch) >= 0x10000}
    assert len(members) == 122 + 4108
    assert not any(ch.isspace() for ch in members), "whitespace separates words and is collapsed, never removed"
    for ch in members:
        assert seller_brand_key(f"Brand {ch}Alpha{ch}") == "brand alpha", hex(ord(ch))


def test_the_blank_characters_are_one_list_in_every_copy_and_read_as_a_space():
    from services.seller_admission.brand_key import BLANK_CODE_POINTS, INVISIBLE_CODE_POINTS

    assert [f"{cp:04X}" for cp in BLANK_CODE_POINTS] == CASES["blank_code_points"]
    assert _migration_set("blank set") == {chr(cp) for cp in BLANK_CODE_POINTS}
    assert not any(a <= cp <= b for cp in BLANK_CODE_POINTS for a, b in INVISIBLE_CODE_POINTS)
    for cp in BLANK_CODE_POINTS:
        for template in ("Brand{}Alpha", "{}Brand{}{}Alpha{}", "Brand{} Alpha", "Brand{}Alpha{}Inc"):
            assert seller_brand_key(template.replace("{}", chr(cp))) == seller_brand_key(template.replace("{}", " "))
            assert seller_brand_key(template.replace("{}", chr(cp))) == "brand alpha"


def test_a_mark_changes_no_key():
    """® and ™ are removed first: wherever they stand, the key is that of the text without them."""
    import itertools

    letters = ("a", "Σ", "ς", "I", "İ", "é", "\u0301", "\u0307", "\u0345", "ㄱ", "ㅏ", "가", "ᆨ", "ｶ", "ﾞ", "ﬁ", " ", ",", "(", "r", ")", "\u3164")
    for a, b, c in itertools.product(letters, repeat=3):
        want = seller_brand_key(a + b + c)
        for mark in ("®", "™"):
            assert seller_brand_key(a + mark + b + c) == want, ascii((a, mark, b, c))
            assert seller_brand_key(mark + a + b + mark + c + mark) == want, ascii((a, b, mark, c))


def test_the_tail_pattern_is_the_same_in_the_migration_and_names_the_companies_words():
    from services.catalog_identity import _BRAND_SUFFIX_TOKENS
    from services.seller_admission.brand_key import TAIL_REVERSED

    assert MIGRATION.read_text(encoding="utf-8").count(f"regexp_replace(reverse(t), '{TAIL_REVERSED}', '')") == 1
    words = re.search(r"\(([a-z|]+)\)", TAIL_REVERSED).group(1).split("|")
    assert sorted(w[::-1] for w in words) == sorted({t.rstrip(".,") for t in _BRAND_SUFFIX_TOKENS if t.rstrip(".,").isalpha()})


def test_no_spelling_of_an_international_domain_gets_past_the_refusal():
    """Amendment 3 item 8: an exclusion for one is refused. Whatever is written around the host, a key with a punycode
    label never comes from a value the check calls ordinary (a stored half-exclusion would match one spelling only)."""
    import itertools

    prefixes = ("", "//", "\\\\", "https://", "https:\\\\", "https:/", "\x01", " ", "\x1b ", "///", "u@", "https://u:p@", "shop.", "www.", ".")
    suffixes = ("", ".", "./p", ".:443", ":443", "\\p", "?x=1", "#f", "/", " ", "\x1b.", ".\x1b.", "@examplestore.example")
    hosts = ("xn--bcher-alpha-thb.example", "shop.xn--bcher-alpha-thb.example", "XN--BCHER-ALPHA-THB.EXAMPLE", "xn--a.co.uk")
    keys = 0
    for a, b, host, c in itertools.product(prefixes, prefixes, hosts, suffixes):
        value = a + b + host + c
        key = seller_registrable_domain(value)
        if key is not None and "xn--" in key:
            keys += 1
            assert is_international_domain(value), repr(value)
    assert keys > 3_000


def test_no_key_has_an_empty_label():
    import itertools

    for labels in itertools.product(("", "a", "www", "co", "uk", "com", "myshopify", "0"), repeat=5):
        for value in (".".join(labels), "https://" + ".".join(labels) + "/p"):
            key = seller_registrable_domain(value)
            assert key is None or "" not in key.split("."), repr(value)


def test_the_trimmed_control_characters_are_one_list_in_both_copies():
    from services.seller_admission.domain import C0

    assert _migration_set("c0 set") == set(C0) == {chr(c) for c in range(1, 32)} - {chr(c) for c in range(1, 32) if chr(c).isspace()}


def test_every_default_ignorable_code_point_is_in_the_list():
    """The Unicode property, as fixed ranges (DerivedCoreProperties.txt, Unicode 14, which newer versions keep: the
    property is stable for the ranges reserved for it). Read here as numbers, so no property class decides at run time."""
    from services.seller_admission.brand_key import BLANK_CODE_POINTS, INVISIBLE_CODE_POINTS

    ours = {cp for a, b in INVISIBLE_CODE_POINTS for cp in range(a, b + 1)} | set(BLANK_CODE_POINTS)
    default_ignorable = [(0xAD, 0xAD), (0x34F, 0x34F), (0x61C, 0x61C), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F),
                         (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F),
                         (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
                         (0xE0000, 0xE0FFF)]
    assert {cp for a, b in default_ignorable for cp in range(a, b + 1)} <= ours
    assert {0x2800, 0xFFFC} <= ours


_PIECES = ("alpha", "beta", "inc", "co", "company", "ltd", "corp", "llc", "zinc", "x", ",", ".", "&", "-", "", "inc.", "co.,", ",inc")


def _model_tail(key: str) -> str:
    """The tail rule written the slow way: take one thing off the end at a time, for as long as there is one."""
    words = ("inc", "llc", "ltd", "corp", "co", "company")
    start, key = key, key.rstrip(" ,")
    while True:
        bare = key.rstrip(".,")
        word = next((w for w in words if bare.endswith(w)), None)
        if word is None or not bare[: len(bare) - len(word)].endswith((" ", ",")):
            break
        key = bare[: len(bare) - len(word)].rstrip(" ,")
    return key or start


def test_the_tail_rule_is_taking_one_word_off_at_a_time():
    """What the pattern does, whatever the pattern is written as."""
    import itertools

    from services.seller_admission.brand_key import _without_tail

    seen = 0
    for n in (1, 2, 3, 4):
        for pieces in itertools.product(_PIECES, repeat=n):
            for separator in (" ", ",", ", "):
                text = separator.join(pieces)
                assert _without_tail(text) == _model_tail(text), repr(text)
                seen += 1
    assert seen > 300_000


def test_runs_of_spaces_cost_nothing_more():
    import time

    start = time.perf_counter()
    for text in ("a" + " " * 200_000 + "b", "a" + "\u200b " * 100_000 + "b", "a" + " (r)" * 20_000,
                 "a" + " \u00ae" * 100_000 + "b", "a" + " \u2122" * 100_000 + "b", "a" + "\u3164" * 200_000 + "b"):
        seller_brand_key(text)
    assert time.perf_counter() - start < 5.0


def test_every_ascii_character_that_is_not_a_host_character_gives_no_domain_key():
    plain = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.")
    cut = set("/?#:@\\")  # they end or split a host
    for code in range(1, 0x180):
        ch = chr(code)
        if ch in plain | cut:
            continue
        assert seller_registrable_domain(f"exa{ch}mple.example") is None, hex(code)


def test_two_different_sellers_never_get_one_key_from_the_rules():
    """The rules take text away. What they leave must still tell these apart."""
    for a, b in [("examplestore.example", "examplestore2.example"), ("a.examplestore.example", "a-examplestore.example"),
                 ("examplestore.example", "examplestore.co.uk"), ("x.myshopify.com", "y.myshopify.com"),
                 ("https://good.example\\@evil.example/", "https://evil.example/"), ("ex_ample.example", "ex-ample.example")]:
        assert seller_registrable_domain(a) and seller_registrable_domain(b)
        assert seller_registrable_domain(a) != seller_registrable_domain(b), (a, b)
    for a, b in [("Alpha", "Beta"), ("Alpha, Beta", "Alpha Beta"), ("Alpha Co Beta", "Alpha Beta"), ("Incase", "Case"),
                 ("Alpha Company Store", "Alpha Store"), ("Alpha,Incase", "Alpha"), ("Coco", "Co"),
                 ("Alpha,Beta", "Alpha Beta"), ("Alpha & Co Beta", "Alpha & Beta")]:
        assert seller_brand_key(a) != seller_brand_key(b), (a, b)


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
    start = time.perf_counter()
    for text in ("," * 500_000, "Brand Alpha" + "," * 500_000, "Brand Alpha" + " ," * 250_000, "\u200b" * 500_000, "Brand Alpha" + "\U000E0041" * 500_000, ", inc" * 100_000):
        seller_brand_key(text)
    assert time.perf_counter() - start < 10.0


# ── the version-dependent code points ─────────────────────────────────────────────────────────────────────


def test_the_version_dependent_list_is_pinned_and_is_what_the_generator_writes():
    import importlib.util
    import unicodedata

    from services.seller_admission.brand_key import VERSION_DEPENDENT_PATH, VERSION_DEPENDENT_UNICODE

    assert hashlib.sha256(VERSION_DEPENDENT_PATH.read_bytes()).hexdigest() == VERSION_DEPENDENT_SHA256, (
        "version_dependent_code_points_v1.json changed: regenerate it with "
        "scripts/ops/gen_seller_admission_version_dependent.py, then update this digest and the gateway's"
    )
    assert VERSION_DEPENDENT_UNICODE == "14.0"
    spec = importlib.util.spec_from_file_location("gen_vd", _REPO / "scripts" / "ops" / "gen_seller_admission_version_dependent.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    if unicodedata.unidata_version != "14.0.0":
        pytest.skip(f"the generator runs on Unicode 14.0; this Python has {unicodedata.unidata_version}")
    assert gen.build() == VERSION_DEPENDENT_PATH.read_text(encoding="utf-8")


def test_a_brand_holding_a_version_dependent_code_point_has_no_key():
    from services.seller_admission.brand_key import is_version_dependent

    # New since 14.0: Cyrillic modifier letters (NFKC moved in 15.0), outlined Latin (NFKC to ASCII in 16.0), a letter
    # cased in 16.0, an ideograph of 15.0 and of 15.1; and U+1171E and U+0295, assigned in 14.0, whose category moved.
    for cp in (0x1E030, 0x1CCD6, 0x10D50, 0xA7CB, 0x31350, 0x2EBF0, 0x1171E, 0x0295):
        raw = f"Brand{chr(cp)}Alpha"
        assert is_version_dependent(raw), hex(cp)
        assert seller_brand_key(raw) is None, hex(cp)
    # Not: assigned in 14.0, removed before anything else, a noncharacter, private use.
    for cp in (0x41, 0x3A3, 0xAC00, 0xE0001, 0xE01F0, 0xFDD0, 0xFFFE, 0xE000, 0xF0000, 0x10FFFD):
        assert not is_version_dependent(f"Brand{chr(cp)}"), hex(cp)
    assert not is_version_dependent("") and not is_version_dependent(None) and not is_version_dependent(42)
    for case in CASES["brand_keys"]:
        assert not is_version_dependent(case["raw"]), case["name"]


def test_every_code_point_that_moves_between_python_and_the_database_is_version_dependent():
    """The NFKC of production's database (Unicode 15.1) and this Python's (14.0) differ on the 62 Cyrillic modifier
    letters; ten combining marks gained a class; neither is a key either copy may compute."""
    import unicodedata

    from services.seller_admission.brand_key import is_version_dependent

    for cp in [*range(0x1E030, 0x1E06E), *range(0x10EFD, 0x10F00), 0x11F41, 0x11F42, 0x1E08F, *range(0x1E4EC, 0x1E4F0)]:
        assert is_version_dependent(chr(cp)), hex(cp)
        assert unicodedata.category(chr(cp)) == "Cn" or unicodedata.unidata_version != "14.0.0", hex(cp)


def test_the_loaded_lookup_is_the_file_for_every_code_point():
    """Every code point, against the file's own ranges: a loader or lookup that drops or shifts a range fails here."""
    from services.seller_admission import brand_key

    doc = json.loads(brand_key.VERSION_DEPENDENT_PATH.read_text(encoding="utf-8"))
    ranges = [(int(a, 16), int(b, 16)) for a, b in doc["ranges"]]
    wanted = bytearray(0x110000)
    for a, b in ranges:
        wanted[a:b + 1] = b"\x01" * (b - a + 1)
    wrong = [cp for cp in range(0x110000) if brand_key._version_dependent_code_point(cp) != bool(wanted[cp])]
    assert wrong == [], [hex(cp) for cp in wrong[:10]]
    assert sum(wanted) == doc["count"]
    # The last range, whose loss a hash of the file would not notice.
    last = ranges[-1][1]
    assert brand_key.is_version_dependent(f"Brand{chr(last)}") and seller_brand_key(f"Brand{chr(last)}") is None


def test_the_generators_check_reports_a_change_in_any_column(monkeypatch):
    """check() fails on a code point outside the set whose NFKC, class, lower case or either sigma form moved."""
    import importlib.util
    import unicodedata

    if unicodedata.unidata_version != "14.0.0":
        pytest.skip("the generator runs on Unicode 14.0")
    spec = importlib.util.spec_from_file_location("gen_vd_check", _REPO / "scripts" / "ops" / "gen_seller_admission_version_dependent.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)

    class Table:
        def __init__(self, moved=None, column=None):
            self.moved, self.column = moved, column

        def __getitem__(self, cp):
            row = [chr(cp), 0, chr(cp), "s", "s"]
            if cp == self.moved:
                row[self.column] = "moved"
            return row

    for column in range(5):
        tables = {sys.executable: ("14.0.0", Table()), "newer": ("99.0.0", Table(0x41, column))}
        monkeypatch.setattr(gen, "_table", lambda python, t=tables: t[python])
        assert gen.check(["newer"]) == [("99.0.0", 1, ["0041"])], column
        assert gen.main(["--check", "newer"]) == 1
    tables = {sys.executable: ("14.0.0", Table()), "newer": ("99.0.0", Table(0x1E030, 3))}
    monkeypatch.setattr(gen, "_table", lambda python, t=tables: t[python])
    assert gen.check(["newer"]) == [("99.0.0", 1, [])], "a moved code point inside the set is not a failure"
