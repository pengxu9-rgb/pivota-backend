"""services/agent_partner_terms.py: the 2026-12-17 partner terms are exactly the text Peng approved.

The SHA-256 below is the controller's hash of reports/partner_terms_2026_12_17_final.txt (81 lines, one final newline).
An acceptance records the hash of the text the page showed, so a reflowed, stripped or edited text would be a different
text under the same version: never change these bytes; a new text is a new version.
"""
from __future__ import annotations

import hashlib

from services import agent_partner_terms as terms

APPROVED_SHA256 = "60e1da62ac433766cbbbf8e8138d7b06a6ac12a5a00b97ff8fa85ff523c3557e"


def test_the_2026_12_17_text_is_byte_identical_to_the_approved_one():
    text = terms.TEXTS["2026-12-17"]
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == APPROVED_SHA256
    assert terms.sha256(text) == APPROVED_SHA256, "the hash an acceptance records is the same one"
    assert text.endswith(".\n") and not text.endswith("\n\n")
    assert text.count("\n") == 81 and "\r" not in text
    assert text.isascii()


def test_the_real_terms_are_not_a_placeholder_and_the_code_default_still_is(monkeypatch):
    assert not terms.is_placeholder("2026-12-17")
    monkeypatch.delenv(terms.VERSION_ENV, raising=False)
    assert terms.current().placeholder, "the default stays the placeholder until the env is set (its own go)"
    monkeypatch.setenv(terms.VERSION_ENV, "2026-12-17")
    now = terms.current()
    assert (now.version, now.text_sha256, now.placeholder) == ("2026-12-17", APPROVED_SHA256, False)
