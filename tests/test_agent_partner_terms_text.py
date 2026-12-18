"""services/agent_partner_terms.py: the 2026-12-17 partner terms are exactly the counsel-reviewed text Peng approved.

The SHA-256 below is the hash of reports/Pivota_Partner_Terms_2026-12-17_v2.md (10632 bytes, markdown, UTF-8), the
text the controller relayed (v2: section 1 no longer limits purchases to US stores, USD and US shipping). An acceptance records the hash of the text the page showed, so a reflowed, stripped or
edited text would be a different text under the same version: never change these bytes; a new text is a new version.
"""
from __future__ import annotations

import hashlib

from services import agent_partner_terms as terms

APPROVED_SHA256 = "b9490827754f12355f9b32704e999ab6931acaeb192eaf3381bb19902c442a9b"


def test_the_2026_12_17_text_is_byte_identical_to_the_approved_one():
    raw = terms.TERMS_2026_12_17_PATH.read_bytes()
    assert (len(raw), hashlib.sha256(raw).hexdigest()) == (10632, APPROVED_SHA256)
    text = terms.TEXTS["2026-12-17"]
    assert text.encode("utf-8") == raw, "decoded and re-encoded without a change: no newline or BOM translation"
    assert terms.sha256(text) == APPROVED_SHA256, "the hash an acceptance records is the file's"
    assert text.startswith("# Pivota Partner Terms\n") and text.endswith(".\n") and "\r" not in text


def test_the_real_terms_are_not_a_placeholder_and_the_code_default_still_is(monkeypatch):
    assert not terms.is_placeholder("2026-12-17")
    monkeypatch.delenv(terms.VERSION_ENV, raising=False)
    assert terms.current().placeholder, "the default stays the placeholder until the env is set (its own go)"
    monkeypatch.setenv(terms.VERSION_ENV, "2026-12-17")
    now = terms.current()
    assert (now.version, now.text_sha256, now.placeholder) == ("2026-12-17", APPROVED_SHA256, False)


def test_the_public_copy_is_any_real_version_never_a_placeholder(monkeypatch):
    monkeypatch.delenv(terms.VERSION_ENV, raising=False)  # published whether or not it is the version in force
    copy = terms.published("2026-12-17")
    assert (copy.version, copy.text_sha256) == ("2026-12-17", APPROVED_SHA256)
    assert terms.published(terms.PLACEHOLDER_VERSION) is None
    assert terms.published("2099-01-01") is None and terms.published("") is None


APPROVED_2026_12_18_SHA256 = "6ead34372d80014460e323647699f787da2f929d3571386d987fe36e3e89809e"
NOTICE_LINE = ("**Section 11 limits liability and requires you to cover certain losses without a dollar cap. "
               "Section 12 gives Hong Kong courts exclusive jurisdiction.**")


def test_the_2026_12_18_text_is_pinned_too():
    raw = terms.TERMS_2026_12_18_PATH.read_bytes()
    assert (len(raw), hashlib.sha256(raw).hexdigest()) == (10478, APPROVED_2026_12_18_SHA256)
    text = terms.TEXTS["2026-12-18"]
    assert text.encode("utf-8") == raw and terms.sha256(text) == APPROVED_2026_12_18_SHA256
    assert not terms.is_placeholder("2026-12-18")


def test_2026_12_18_differs_from_2026_12_17_only_by_its_version_line_and_the_removed_summary_line():
    old = terms.TEXTS["2026-12-17"].split("\n")
    new = terms.TEXTS["2026-12-18"].split("\n")
    assert old[2] == "Version 2026-12-17" and new[2] == "Version 2026-12-18"
    assert old[6] == NOTICE_LINE and old[7] == ""
    assert new == old[:2] + ["Version 2026-12-18"] + old[3:6] + old[8:]
    assert NOTICE_LINE not in terms.TEXTS["2026-12-18"]
    assert "## 11. Warranties and liability" in new and "## 12. Changes, notices and governing law" in new


def test_2026_12_17_stays_published_after_the_new_version_is_in_force(monkeypatch):
    monkeypatch.setenv(terms.VERSION_ENV, "2026-12-18")
    now = terms.current()
    assert (now.version, now.text_sha256, now.placeholder) == ("2026-12-18", APPROVED_2026_12_18_SHA256, False)
    assert terms.published("2026-12-17").text_sha256 == APPROVED_SHA256, "an acceptance names its version"
