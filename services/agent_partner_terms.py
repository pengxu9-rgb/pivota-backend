"""The partner terms an agent's portal owner accepts before its production purchases open (migration 333).

Design: reports/agent_self_service_go_live_design_2026_12_17.md, section 3a (Peng 12-17: "yes, build it with a
placeholder version").

THE CURRENT VERSION is AGENT_PARTNER_TERMS_VERSION (read per call), default PLACEHOLDER_VERSION. Its text is TEXTS[version],
kept in this file, so a version always names exactly one text and the SHA-256 recorded with an acceptance is the hash
of what the page showed. A version with no text here is not offered (the go-live terms route answers 503).

A PLACEHOLDER (any version starting "placeholder-") NEVER satisfies the production check: there the fifth check
answers `terms_placeholder` until Peng supplies the real text and version (added to TEXTS, then the env set). Accepting
a placeholder is still recorded, so the flow can be tried end to end; it opens nothing in production. The sandbox has
no terms check (nothing is charged there).

A NEW VERSION (or edited text) means earlier acceptances no longer count: the check answers `terms_not_accepted`, and
an approved production agent drops back to not_ready (an `unapproved` / `terms_changed` event, with a notice).
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

VERSION_ENV = "AGENT_PARTNER_TERMS_VERSION"
PLACEHOLDER_PREFIX = "placeholder-"
PLACEHOLDER_VERSION = "placeholder-2026-12-17"

PLACEHOLDER_TEXT = """PLACEHOLDER: these are not Pivota's partner terms.

Pivota has not published its partner terms for agents yet. This text stands in for them so the acceptance step can be
built and tried. Accepting it is recorded, but it does not open live purchases. When the real terms are published,
the account owner is asked to accept them here.
"""

#: The partner terms in force from 2026-12-17: counsel-reviewed (v2: not limited to the US market), replacing earlier
#: unshipped drafts under the same version (Peng 12-17, via the controller; section 11 accepted as drafted). Markdown, UTF-8, read as BYTES from
#: agent_partner_terms_2026-12-17.md beside this file (shipped in the image: the Dockerfile copies the repo, and
#: .dockerignore leaves services/ in). Never reflow, strip or edit it: tests/test_agent_partner_terms_text.py pins its
#: SHA-256. In force once AGENT_PARTNER_TERMS_VERSION=2026-12-17 is set (its own go); the code's default stays the
#: placeholder.
TERMS_2026_12_17_VERSION = "2026-12-17"
TERMS_2026_12_17_PATH = Path(__file__).with_name("agent_partner_terms_2026-12-17.md")
TERMS_2026_12_17 = TERMS_2026_12_17_PATH.read_bytes().decode("utf-8")

#: 2026-12-18: the 2026-12-17 text with two changes only (Peng 12-18): its version line, and the bold summary line
#: before section 1 ("Section 11 limits liability ... Section 12 gives Hong Kong courts exclusive jurisdiction.")
#: removed, with the blank line after it. Sections 11 and 12 themselves are unchanged. Pinned the same way
#: (tests/test_agent_partner_terms_text.py). In force once AGENT_PARTNER_TERMS_VERSION=2026-12-18 is set (its own go);
#: an owner who accepted 2026-12-17 is then asked to accept this version.
TERMS_2026_12_18_VERSION = "2026-12-18"
TERMS_2026_12_18_PATH = Path(__file__).with_name("agent_partner_terms_2026-12-18.md")
TERMS_2026_12_18 = TERMS_2026_12_18_PATH.read_bytes().decode("utf-8")

#: Every offered version and its exact text. A new version is added here, never edited in place: a change of text is a
#: new version.
TEXTS: Dict[str, str] = {
    PLACEHOLDER_VERSION: PLACEHOLDER_TEXT,
    TERMS_2026_12_17_VERSION: TERMS_2026_12_17,
    TERMS_2026_12_18_VERSION: TERMS_2026_12_18,
}


@dataclass(frozen=True)
class Terms:
    version: str
    text: str
    text_sha256: str

    @property
    def placeholder(self) -> bool:
        return is_placeholder(self.version)


def is_placeholder(version: str) -> bool:
    return str(version or "").startswith(PLACEHOLDER_PREFIX)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def current() -> Optional[Terms]:
    """The terms in force, or None when the configured version has no text here (nothing is offered)."""
    version = (os.getenv(VERSION_ENV) or "").strip() or PLACEHOLDER_VERSION
    text = TEXTS.get(version)
    if text is None:
        return None
    return Terms(version=version, text=text, text_sha256=sha256(text))


def published(version: str) -> Optional[Terms]:
    """A REAL version's exact text, for its public copy (GET /partner-terms/{version}); None for a placeholder or a
    version with no text here. Any real version stays readable, in force or not: an acceptance names its version."""
    text = TEXTS.get(str(version or ""))
    if text is None or is_placeholder(version):
        return None
    return Terms(version=version, text=text, text_sha256=sha256(text))
