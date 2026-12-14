"""ADR-032 M11 item 2 review finding F4: the deposit gate's `gtin` basis on a family key.

resolve_deposit_content_key gives the `gtin` basis (depositable, confidence 1.0) to any key once a
barcode is present. A door-written key is the family key make_content_key(brand, title), which several
shades can share, so a deposit on it lands on all of them. With CONTENT_KEY_DEPOSIT_GTIN_STRICT on, the
`gtin` basis needs the key to be the barcode-folded form of the same brand, title and barcode; any other
key falls through to identity / reviewed / unresolved. Off (the default): the gate exactly as before.
"""
from __future__ import annotations

import pytest

from services import catalog_identity as ci
from services.catalog_identity import (
    DEPOSIT_BASIS_GTIN,
    DEPOSIT_BASIS_IDENTITY,
    DEPOSIT_BASIS_REVIEWED,
    DEPOSIT_BASIS_UNRESOLVED,
    make_content_key,
    resolve_deposit_content_key,
    resolve_deposit_content_key_for_row,
)

FLAG = ci.CONTENT_KEY_DEPOSIT_GTIN_STRICT_ENV
BRAND, TITLE, GTIN = "Example Brand", "Example Tint", "0012345678905"
FAMILY = make_content_key(BRAND, TITLE)
FOLDED = make_content_key(BRAND, TITLE, GTIN)


@pytest.fixture
def strict(monkeypatch):
    monkeypatch.setenv(FLAG, "1")


@pytest.fixture
def off(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)


def test_off_a_family_key_with_a_barcode_keeps_the_gtin_basis_as_before(off):
    r = resolve_deposit_content_key(brand=BRAND, title=TITLE, gtin=GTIN, existing_content_key=FAMILY)
    assert (r.basis, r.content_key, r.confidence, r.is_depositable) == (DEPOSIT_BASIS_GTIN, FAMILY, 1.0, True)


def test_strict_a_family_key_with_a_barcode_is_not_gtin_grounded(strict):
    r = resolve_deposit_content_key(brand=BRAND, title=TITLE, gtin=GTIN, existing_content_key=FAMILY)
    assert (r.basis, r.content_key, r.is_depositable) == (DEPOSIT_BASIS_UNRESOLVED, FAMILY, False)


@pytest.mark.parametrize("kwargs,basis", [
    ({"identity_confidence": 0.95}, DEPOSIT_BASIS_IDENTITY),
    ({"review_state": "reviewed"}, DEPOSIT_BASIS_REVIEWED),
    ({"identity_confidence": 0.2}, DEPOSIT_BASIS_UNRESOLVED),
])
def test_strict_a_family_key_falls_through_to_the_other_rules(strict, kwargs, basis):
    r = resolve_deposit_content_key(brand=BRAND, title=TITLE, gtin=GTIN, existing_content_key=FAMILY, **kwargs)
    assert (r.basis, r.content_key) == (basis, FAMILY)


def test_strict_a_folded_key_keeps_the_gtin_basis(strict):
    r = resolve_deposit_content_key(brand=BRAND, title=TITLE, gtin=GTIN, existing_content_key=FOLDED)
    assert (r.basis, r.content_key, r.is_depositable) == (DEPOSIT_BASIS_GTIN, FOLDED, True)


def test_strict_no_stored_key_mints_the_folded_key_on_the_gtin_basis(strict):
    r = resolve_deposit_content_key(brand=BRAND, title=TITLE, gtin=GTIN)
    assert (r.basis, r.content_key) == (DEPOSIT_BASIS_GTIN, FOLDED)


def test_strict_a_folded_key_of_another_barcode_is_not_gtin_grounded(strict):
    other = make_content_key(BRAND, TITLE, "0098765432109")
    r = resolve_deposit_content_key(brand=BRAND, title=TITLE, gtin=GTIN, existing_content_key=other)
    assert r.basis == DEPOSIT_BASIS_UNRESOLVED


def test_strict_a_key_with_no_brand_or_title_to_check_is_not_gtin_grounded(strict):
    r = resolve_deposit_content_key(brand=None, title=None, gtin=GTIN, existing_content_key=FOLDED)
    assert r.basis == DEPOSIT_BASIS_UNRESOLVED


def test_strict_the_row_wrapper_reads_the_same_rule(strict):
    row = {"brand": BRAND, "title": TITLE, "barcode": GTIN, "content_key": FAMILY}
    assert resolve_deposit_content_key_for_row(row).basis == DEPOSIT_BASIS_UNRESOLVED
    assert resolve_deposit_content_key_for_row({**row, "content_key": FOLDED}).basis == DEPOSIT_BASIS_GTIN


@pytest.mark.parametrize("value,on", [("1", True), ("true", True), (" On ", True), ("yes", True),
                                      ("", False), ("0", False), ("shadow", False)])
def test_the_flag_reads_like_the_other_identity_flags(monkeypatch, value, on):
    monkeypatch.setenv(FLAG, value)
    assert ci.deposit_gtin_strict_enabled() is on
