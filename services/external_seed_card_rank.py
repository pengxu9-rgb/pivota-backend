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


def _mentions(text: str, alternatives: str) -> bool:
    if not alternatives or not text:
        return False
    for hit in re.finditer(r"\b(?:" + alternatives + r")\b", text):
        before = text[max(0, hit.start() - 24):hit.start()]
        if re.search(r"\b(?:no|not|without|avoid|free of|not for|not suitable for) (?:a |an )?$", before):
            continue
        if not re.match(r" free\b", text[hit.end():hit.end() + 6]):
            return True
    return False


def _attributes(query: str) -> list[tuple[str, str]]:
    signals = [(direct, related) for direct, related in _ATTRIBUTES if _mentions(query, direct)]
    for word in _LITERAL_ATTRIBUTES:
        if _mentions(query, word):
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
    attributes = _attributes(normalized)

    def key(item: dict[str, Any]) -> tuple[int, int, int, int]:
        raw = str(item.get("title") or "")
        title = _text(raw)
        if title == normalized:
            return (2, 0, 0, 0)
        if not title_type.search(raw):
            return (0, 0, 0, 0)
        description = _text(str(item.get("description") or "")[:4096]) if attributes else ""
        covered = direct_hits = title_hits = 0
        for direct, related in attributes:
            named = _mentions(title, direct)
            exact = named or _mentions(description, direct)
            in_title = named or (not exact and _mentions(title, related))
            covered += int(exact or in_title or _mentions(description, related))
            direct_hits += int(exact)
            title_hits += int(in_title)
        return (1, covered, direct_hits, title_hits)

    ordered = sorted((cards[i] for i in indices), key=key, reverse=True)
    for i, item in zip(indices, ordered):
        cards[i] = item
