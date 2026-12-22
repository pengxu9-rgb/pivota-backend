"""The currency a store page itself states, in its own markup. Evidence about the page only, never a price."""
from __future__ import annotations

import re

_SCRIPT_CURRENCY = re.compile(
    r""""priceCurrency"\s{0,9}:\s{0,9}"([A-Za-z]{3})"|"""
    r"""\bShopify\.currency\s{0,9}=\s{0,9}\{\s{0,9}"active"\s{0,9}:\s{0,9}"([A-Za-z]{3})\"""")
_SHOPIFY_RATE = re.compile(r"""\bShopify\.currency\s{0,9}=\s{0,9}\{[^{}]{0,200}?"rate"\s{0,9}:\s{0,9}"([0-9.]{1,20})\"""")
# A tag that states it: <meta property="og:price:currency" content="USD">, or schema.org microdata on any element,
# <meta itemprop="priceCurrency" content="USD"> or <span itemprop="priceCurrency">USD</span>.
_CURRENCY_NAME = re.compile(r"""\b(?:og|product):price:currency\b|\bitemprop\s{0,9}=\s{0,9}["']?priceCurrency\b""", re.I)
_TAG_CONTENT = re.compile(r"""\scontent\s{0,9}=\s{0,9}(?:"([^"]{0,40})"|'([^']{0,40})'|([^\s"'>]{1,40}))""", re.I)
_TAG_SPAN = 300


def _tag_currency(text: str, at: int) -> str | None:
    """The currency stated by the tag around `at`: None when that is no such tag, "" when its value is unreadable."""
    start = text.rfind("<", max(0, at - _TAG_SPAN), at)
    end = text.find(">", at, at + _TAG_SPAN)
    if start < 0 or end < 0 or text.find(">", start, at) >= 0 or text.find("<", at, end) >= 0:
        return None
    tag = text[start:end]
    microdata = text[at] in "iI"
    if not microdata and tag[1:6].lower() not in ("meta ", "meta\n", "meta\t", "meta\r"):
        return None
    content = _TAG_CONTENT.search(tag)
    if content:
        value = next(group for group in content.groups() if group is not None)
    else:
        value = text[end + 1:end + 41].split("<")[0] if microdata else ""
    value = value.strip().rstrip("/")  # an unquoted value in a self-closing tag keeps the slash
    return value.upper() if re.fullmatch(r"[A-Za-z]{3}", value) else ""


def stated(text: str) -> set[str]:
    """Every currency the page states. "" stands for a statement whose value is unreadable."""
    found = {(match[1] or match[2]).upper() for match in _SCRIPT_CURRENCY.finditer(text)}
    found.update(value for match in _CURRENCY_NAME.finditer(text)
                 if (value := _tag_currency(text, match.start())) is not None)
    return found


def converted(text: str) -> bool:
    """Shopify shows prices converted from the store's own currency. Text a merchant typed is not converted with them."""
    return any(not re.fullmatch(r"1(?:\.0*)?", rate) for rate in _SHOPIFY_RATE.findall(text))
