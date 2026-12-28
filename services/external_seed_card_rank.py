"""Stable, query-specific ordering of eligible external cards before pagination."""
from __future__ import annotations

import re
from typing import Any, Callable

from services.external_seed_search import _requested_product_pattern

# Explicit shopper terms on the left. Related wording is weaker than the
# actual requested phrase. No inference of efficacy, shade or availability.
_ATTRIBUTES = (
    ("dark skin|deep skin", "deep complexion|dark complexion|deep skin tones|deep shades"),
    ("warm undertone|warm undertones", "warm tones|warm shade|golden undertone|warm undertone shade"),
    ("cool undertone|cool undertones", "cool tones|cool shade|cool undertone shade"),
    ("olive skin", "olive undertone|olive complexion"),
    ("medium deep", "medium to deep"),
    ("medium warm", "warm medium"),
    ("fine lines|fine line", "wrinkles|wrinkle|anti aging|anti ageing|firming"),
    ("wrinkles|wrinkle", "fine lines|anti aging|anti ageing"),
    ("dark spots|dark spot", "hyperpigmentation|discoloration|discolouration"),
    ("dull skin|dullness", "dull|brightening|brighten|radiance|radiant|glow|illuminating"),
    ("dry skin", "dryness|dry|nourishing|moisturizing|moisturising|hydrating|hydration"),
    ("dehydrated skin", "dehydration|hydrating|hydration"),
    ("oily skin", "oily|oil control|excess oil"),
    ("sensitive skin", "sensitive"),
    ("combination skin", "combination"),
    ("eczema", "atopic"),
    ("acne", "acne prone|blemishes"),
    ("gentle", "mild|sensitive"),
    ("no white cast", "without white cast|without a white cast|white cast free"),
    ("peptide|peptides", ""),
)
_LITERAL_ATTRIBUTES = (
    "retinol", "niacinamide", "vitamin c", "zinc oxide", "glycolic acid",
    "squalane", "panthenol", "centella", "mugwort", "rice", "mineral",
    "dark circles", "blackheads", "redness", "firming", "hydrating", "spf",
    "matte", "shimmer", "waterproof", "long lasting", "berry", "coral",
    "red", "burgundy", "mauve", "black", "white", "nude", "clear", "gold",
)


def _text(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").lower()))


# Scope a denial to the next few words in its clause. This covers intervening
# predicates ("does not contain", "not recommended for") without treating a
# negative statement anywhere in a long description as a veto on the product.
_DENIAL = re.compile(
    r"\b(?:no|not|never|without|avoid|unsuitable|lacks?|lacking|free (?:of|from))"
    r"(?: [a-z0-9]+){0,5} $"
)
# A bare list separator keeps a coordinated exclusion together. Only reset
# before a new predicate. A bare verb can still share "does not" with the
# first verb, as in "does not contain ... and include ...".
_NEW_CLAIM = re.compile(
    r"\b(?:but|however)\b|(?:,\s*|\band\s+)(?=(?:also\s+)?(?:"
    r"contains|includes|features|with|"
    r"(?:(?:is|are)\s+)?(?:suitable|ideal|recommended|designed|intended)\s+for|"
    r"(?:(?:is|are)\s+)?(?:enriched|made|formulated)\s+with)\b)"
)
# An exclusion that is itself a named attribute binds its own "no" or
# "without". A following "for" or "with" can introduce another constraint.
_BOUND_EXCLUSION = re.compile(r"\b(?:" + "|".join(
    re.escape(phrase) for pair in _ATTRIBUTES for alternatives in pair
    for phrase in alternatives.split("|") if phrase.startswith(("no ", "without "))
) + r")(?= (?:for|with) )")


def _attribute_text(value: str) -> str:
    text = re.sub(r"n['’]t\b", " not", value.lower())
    text = _NEW_CLAIM.sub(";", text)
    words = " ".join(re.findall(r"[a-z0-9]+|[.!?;\n]", text))
    return _BOUND_EXCLUSION.sub(r"\g<0> ;", words)


def _evidence(text: str, alternatives: str) -> int:
    """A denial (-1) outweighs a mention (1). Missing evidence is neutral (0)."""
    if not alternatives or not text:
        return 0
    found = 0
    for hit in re.finditer(r"\b(?:" + alternatives + r")\b", text):
        before = text[max(0, hit.start() - 96):hit.start()]
        if _DENIAL.search(before) or re.match(r" free\b", text[hit.end():hit.end() + 6]):
            return -1
        found = 1
    return found


def _attributes(query: str) -> list[tuple[str, str]]:
    signals = [(direct, related) for direct, related in _ATTRIBUTES if _evidence(query, direct) > 0]
    for word in _LITERAL_ATTRIBUTES:
        if _evidence(query, word) > 0:
            signals.append((word, ""))
    return signals


def rerank_external_cards(
    cards: list[dict[str, Any]], query: str, is_external: Callable[[dict[str, Any]], bool],
) -> None:
    """Permute only external slots. Ties retain the upstream relevance order."""
    if len(cards) < 2:
        return
    pattern = _requested_product_pattern(query, postgres=False)
    if not pattern:
        return
    indices = [i for i, item in enumerate(cards) if is_external(item)]
    if len(indices) < 2:
        return
    title_type = re.compile(pattern, re.IGNORECASE)
    normalized = _text(query)
    attributes = _attributes(_attribute_text(query))

    def key(item: dict[str, Any]) -> tuple[int, int, int, int]:
        raw = str(item.get("title") or "")
        same_title = _text(raw) == normalized
        if not same_title and not title_type.search(raw):
            return (0, 0, 0, 0)
        if not attributes:
            return (2 if same_title else 1, 0, 0, 0)
        title = _attribute_text(raw)
        description = _attribute_text(str(item.get("description") or "")[:4096])
        covered = direct_hits = title_hits = 0
        for direct, related in attributes:
            named = _evidence(title, direct)
            detail = _evidence(description, direct)
            # Inspect aliases even when a title matches. In "not for A or B
            # skin" only B has the full phrase, but both are denied.
            title_alias = _evidence(title, related)
            detail_alias = _evidence(description, related)
            if min(named, detail, title_alias, detail_alias) < 0:
                return (1, 0, 0, 0)
            if named or detail:
                direct_hits += 1
            else:
                named, detail = title_alias, detail_alias
            covered += named or detail
            title_hits += named
        return (2, 0, 0, 0) if same_title else (1, covered, direct_hits, title_hits)

    ordered = sorted((cards[i] for i in indices), key=key, reverse=True)
    for i, item in zip(indices, ordered):
        cards[i] = item
