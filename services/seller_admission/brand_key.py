"""The ADR-033 brand key (S1, as amended by Amendment 3 item 7).

    step(raw)             = NFKC(tail(services.catalog_identity.normalize_brand(NFKC(raw without ™, ® and the invisible
                            characters, its blank ones as spaces)))), '' read as None; `tail` takes trailing commas and
                            suffixes off
    seller_brand_key(raw) = step(raw), kept only when step(step(raw)) == step(raw); else None

`normalize_brand` lower-cases with str.lower, removes the marks it knows (®, ™, "(r)", "(tm)"), strips trailing
company-suffix tokens (Inc, LLC, Ltd, Corp, Co, Company) and collapses whitespace.

LOWER CASE, NOT CASE FOLDING (owner decision, Amendment 3 item 7). Postgres has no case folding before version 18,
and the database copy (migration 303, `seller_brand_key(text)`) must give the same key. So German sharp s stays
"ß" (casefold would give "ss"). The database copy lower-cases with the ICU root collation ("und-x-icu"), which,
like str.lower, lowers in context (a capital sigma ending a word becomes "ς", U+0130 becomes "i" + U+0307) and does
not depend on the database's own LC_CTYPE.

ONE STEP BEFORE NFKC. NFKC rewrites the trade mark sign U+2122 as the two letters "TM", which `normalize_brand`
then lower-cases into the brand ("Brand Alpha™" would key as "brand alphatm"). `normalize_brand` exists to remove
that sign, so it is removed before NFKC, and ® with it: removed after the spaces are collapsed it would leave runs of
them, and removed after lower case it would end a word (a capital sigma before it would lower-case to "ς").

NFKC AGAIN AFTER LOWER CASE. Lower-casing NFKC text can leave text that is not NFKC: "Ϊ́" (U+03AA U+0301) is NFKC,
and lower-cases to "ΐ" decomposed, whose NFKC is U+0390. Without the second NFKC the key would not be its own key,
and migration 303's CHECK (`brand_key = seller_brand_key(brand_key)`) would refuse it.

VERSION-DEPENDENT TEXT, NO KEY. A brand holding a code point the copies' Unicode versions can read differently
(VERSION_DEPENDENT_PATH) gets None here and in the gateway. The database copy, never replaced, still gives it a key:
the admin write refuses it by name, and a reader asks the database rather than reading None as "no brand".

ITS OWN KEY, OR NONE. A key is kept only when it maps to itself, in both copies, so the CHECK accepts every key the
function returns. No case in the shared file needs this; it is the guarantee, not a rule that changes any of them.

NOT `services.offer_seller_identity.normalize_brand`: that one empties every non-Latin name.

An accented and an unaccented spelling stay two keys until ADR-032's alias table joins them (S1).
"""

from __future__ import annotations

import json
import re
import unicodedata
from bisect import bisect_right
from pathlib import Path
from typing import Any, Optional

from services.catalog_identity import normalize_brand

#: Removed before NFKC (see the module docstring).
PRE_NFKC_MARKS = ("™", "®")

#: The brand key every admission may carry instead of a brand: every brand (S1). Only `excluded` and
#: `established` records may use it (migration 303's CHECK).
WILDCARD_BRAND = "*"


#: Removed with them: characters a reader cannot see, as code points (first, last). Control characters that Python does
#: not count as whitespace, every default-ignorable code point (joiners, direction marks, fillers, variation
#: selectors, tags, and those reserved for more) but the two in BLANK_CODE_POINTS, and the object replacement character.
#: Python's whitespace is not among them: it separates words and is collapsed. The same list is in migration 303, in the
#: gateway's twin and in the shared case file ("invisible_code_points"); no Unicode category, whose members move with the
#: Unicode version.
INVISIBLE_CODE_POINTS = (
    (0x0001, 0x0008),
    (0x000E, 0x001B),
    (0x007F, 0x0084),
    (0x0086, 0x009F),
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFF0, 0xFFFC),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
_INVISIBLE = {cp: None for first, last in INVISIBLE_CODE_POINTS for cp in range(first, last + 1)}
#: Read as a space, before NFKC (which would turn the last two into U+1160): the blank braille pattern, the Hangul filler
#: and its halfwidth form. A browser draws a gap for them, so to a reader they separate words. The same list in migration
#: 303, in the gateway's twin and in the shared case file ("blank_code_points").
BLANK_CODE_POINTS = (0x2800, 0x3164, 0xFFA0)
_BEFORE_NFKC = {**_INVISIBLE, **dict.fromkeys(BLANK_CODE_POINTS, " "), **{ord(mark): None for mark in PRE_NFKC_MARKS}}
#: The commas and company suffixes at the end of a normalised brand, read backwards so that one pass from the end takes
#: them all, however many: "Brand Alpha, Inc." leaves "brand alpha,", and "Brand Alpha,Inc" is one word until here. A
#: comma inside a name is not touched. The same text in migration 303 and in the gateway's twin.
TAIL_REVERSED = "^[ ,]*([.,]*(cni|cll|dtl|proc|oc|ynapmoc)[ ,]+)*"
_TAIL = re.compile(TAIL_REVERSED)


#: Code points whose NFKC, lower case, combining class or effect on a final sigma can differ between the Unicode
#: versions the copies use: this Python (Unicode 14.0, the version the rule is built on), the database's NFKC and ICU
#: (migration 303's functions), and the gateway's Node. A brand whose text holds one gets no key from this copy or the
#: gateway's: an exclusion for it is refused ("version_dependent_brand"), and a reader asks the database instead of
#: reading None as "no brand". The set is every code point unassigned in Unicode 14.0, less INVISIBLE_CODE_POINTS
#: (removed before anything else) and the noncharacters, plus U+0295 and U+1171E; generated from the Unicode tables by
#: scripts/ops/gen_seller_admission_version_dependent.py, which also checks it against newer versions, and pinned by
#: sha256 here and in the gateway. Rerun the check when Python, Node, ICU or Postgres moves. Read on the raw text,
#: before NFKC: on a newer version NFKC may already have folded the character away.
VERSION_DEPENDENT_PATH = Path(__file__).with_name("version_dependent_code_points_v1.json")
_VERSION_DEPENDENT = json.loads(VERSION_DEPENDENT_PATH.read_text(encoding="utf-8"))
VERSION_DEPENDENT_UNICODE = _VERSION_DEPENDENT["unicode_version"]
_VD_STARTS = [int(a, 16) for a, _ in _VERSION_DEPENDENT["ranges"]]
_VD_ENDS = [int(b, 16) for _, b in _VERSION_DEPENDENT["ranges"]]


def _version_dependent_code_point(cp: int) -> bool:
    i = bisect_right(_VD_STARTS, cp) - 1
    return i >= 0 and cp <= _VD_ENDS[i]


def is_version_dependent(raw: Any) -> bool:
    """True when `raw` holds a code point whose key could differ between the copies (see VERSION_DEPENDENT_PATH)."""
    if not isinstance(raw, str) or raw.isascii():
        return False
    return any(_version_dependent_code_point(ord(ch)) for ch in raw)


def _without_tail(key: str) -> str:
    """Where that would leave nothing (",,,"), nothing is taken. A brand of company words only has no key."""
    kept = key[: len(key) - _TAIL.match(key[::-1]).end()]
    return kept or key


def _brand_key_step(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    text = unicodedata.normalize("NFKC", raw.translate(_BEFORE_NFKC))
    # Runs of spaces first: normalize_brand's own pattern is quadratic in them, and removing characters can leave long ones.
    key = unicodedata.normalize("NFKC", _without_tail(normalize_brand(" ".join(text.split()))))
    return key or None


def seller_brand_key(raw: Any) -> Optional[str]:
    """The brand key of `raw`, or None: when nothing is left (no admission is written or read for it), and when `raw`
    holds a version-dependent code point (is_version_dependent tells the two apart; the second is not "no brand")."""
    if is_version_dependent(raw):
        return None
    key = _brand_key_step(raw)
    if key is None or _brand_key_step(key) != key:
        return None
    return key
