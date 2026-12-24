"""Whether a page's script data, or data in one of its attributes, lists several items or several values of an option.

Shops that draw their options in the browser have them only here. This is a search, not a parser: the data stands in
JSON, in script code, or escaped inside a string. It never names an item and never says that there is no choice. What it
finds keeps the refusal that a link without an ID gets, so a doubt counts as a choice: also the options of a suggested
product, because nothing here says for certain whose they are. The caller leaves out what stands in the box of them.
"""
from __future__ import annotations

import re
from urllib.parse import unquote

from services.payment_orchestration.read_form_options import said_elsewhere

_ONE = r"(?:size|colou?r|flavou?r|scent|shade|swatch|variant|variation|combination|sku)"
_LISTS = r"(?:list|items|data|infos?|map|array)"
# `"sizes": [`, `availableSizes = [`, `\"skuList\":[`, `"variants({\"first\":9})":{`, `skus: JSON.parse("[`, and a list in a
# wrapper: `"variants":{"nodes":[`. Analytics often has only the IDs: `"variantIds":[`, `data-variant-ids`, `variantsById`.
_LIST = re.compile(r"(" + _ONE + r"(?:e?s)?(?:[_-]?(?:" + _LISTS + r"|options|values|ids|by_?id))?|child_?products"
                   r"|options?|values|choices|selections)"
                   r"(?:\([^()]{0,200}\))?(\\*)([\"'`]?)\s*[:=]\s*(?:[\w$.]{1,40}\(\s*)?(?:\\*[\"'`])?"
                   r"(\[|\{(?:[^\[\]{}]{0,200}?(?<![\w-])[\"'`]?(?:nodes|edges|data|items|results)\\*[\"'`]?\s*:\s*\[)?)", re.I | re.A)
# An object has one entry for each item under these names. Under the others it is one thing with its settings.
_MAP = re.compile(r"(?:variants|variations|combinations|skus|swatches)(?:_?(?:" + _LISTS + r"|by_?id))?|(?:variant|variation|sku)_?(?:map|items)", re.I)
_KEY = re.compile(r"[\w$-]*\Z")
# Whose list a key says that it is, where it is no product's.
_THEIRS = re.compile(r"ads?|banner|breakpoint|chart|consent|cookie|delivery|device|facet|filter|financing|font|icon|image|img"
                     r"|installments?|payment|pickup|screen|selected|slot|theme|thumb(?:nail)?")
_SETTING = re.compile(r"page_?sizes?|default_?(?:options?|values?)|\AtxVariants\Z", re.I)  # The last one: ways to pay.
# Magento lists its own routes, each with the parts of the page that it changes: `"checkout\/cart\/updateItemOptions":[`.
_ROUTE = re.compile(r"\w\\*/update[a-z_-]*\Z", re.I | re.A)
# VTEX has rules for the badges on a picture under this name: which one is shown when the product has which property.
_BADGES = re.compile(r"\s*\{(?=[^{}\[\]]{0,300}\bvisibleWhen\b)[^{}\[\]]{0,300}\bdisplayValue\b", re.A)
# Pictures and advertisements have sizes too: `[[300, 250], ...]`, `[300, 250]`, `["(max-width: 40em) 50vw", ...]`.
_SLOTS = re.compile(r"\s*(?:\[|\\*[\"']\(|[0-9]{3,4}\s*,\s*[0-9]{2,4}\s*\])")
_TOKEN = re.compile(r"(?<!\\)(\\*)([\"'`])|[\[\]{}(),]")
_ENDS = ("]", "}", ")")
# What the data says about its product in one word.
_SAYS = re.compile(
    r"has[_-]?(?:variants?|variations?|options?|sizes|colou?rs|skus)\\*[\"']?\s*[:=]\s*\\*[\"']?(?:true|1)\b"
    r"|has[_-]?only[_-]?default[_-]?variant\\*[\"']?\s*[:=]\s*\\*[\"']?false\b"
    r"|(?:variant|variation|sku|option)s?[_-]?count\\*[\"']?\s*[:=]\s*\\*[\"']?(?:[2-9]|[1-9][0-9])"
    r"|type(?:[_-]?id)?\\*[\"']?\s*[:=]\s*\\*[\"'](?:configurable|variable)\b", re.I)
# One value of an option, whatever the list around it is called: `{"sku": "a", "size": "S"}`.
_VALUE = re.compile(r"(?<![\w$.-])[\"']?(size|colou?r|flavou?r|scent|shade)(?:_?(?:name|label|value|code))?\\*[\"']?\s*:\s*"
                    r"\\*[\"']([^\"'\\]{1,40})\\*[\"']", re.I | re.A)
_LOOKS = re.compile(r"#.*|(?:rgb|hsl|var|calc)a?\(.*|inherit|transparent|currentcolor|[0-9.]+(?:px|r?em|vw|vh|%|x)|[0-9]+px/[0-9]+px"
                    r"|[0-9]+ ?x ?[0-9]+|(?-i:[a-z]*(?:primary|secondary|dark|light|default|none|auto|full|cover|contain|small"
                    r"|medium|large|thumbnail|thumb|normal|compact|flexible|responsive|invisible|sm|md|lg))", re.I | re.S)
# Names in coded quotes: all of that data is coded. A coded quote elsewhere is an inch mark in a name.
_CODED = re.compile(r"(?:&(?:quot|q|#34);|%22|(?<!\\)\\+(?:u00|x)22)\s*(?::|%3a|\\+(?:u00|x)3a)", re.I)
_QUOTE = re.compile(r"&(?:quot|q|#34);")
_ESCAPED = re.compile(r"(?<!\\)\\+(?:u00|x)(22|27|2c|3a|5b|5d|7b|7d)", re.I)
# For all the lists of one page together, in letters. A page that takes more is no shop's, and counts as a choice.
_WORK = 10_000_000


def choice(text):
    """The first thing in this text, all of the page's data one after the other, that lists more than one: a word of
    ours for the log. None without one."""
    found = _search(text)
    if not found and _CODED.search(text):
        found = _search(_ESCAPED.sub(lambda m: chr(int(m[1], 16)), _QUOTE.sub('"', unquote(text))))
    return found


def _search(text):
    if _SAYS.search(text):
        return "statement"
    values = {}
    for key, value in _VALUE.findall(text):
        if not _LOOKS.fullmatch(value.strip()):
            values.setdefault(key.lower(), set()).add(value.strip().lower())
    for key, several in values.items():
        if len(several) > 1:
            return key
    master = "masterVariant" in text  # The others stand beside it, so one more is enough.
    left = _WORK
    for m in _LIST.finditer(text):
        left -= 200
        if _product(text, m):
            left = _after(text, m.end(), len(m[2]), m[3], left)
            if master and m[1].lower() == "variants" and text[m.end():m.end() + 40].lstrip()[:1] != "]":
                return "variants"
        if left < 0:
            return m[1].lower()
    return None


def _product(text, found):
    """Whether the list may be a product's."""
    if found[4] == "{" and not _MAP.fullmatch(found[1]):
        return False
    if found[1].lower() in ("size", "sizes") and _SLOTS.match(text, found.end()):
        return False
    key = _KEY.search(text, max(0, found.start() - 40), found.start())[0] + found[1]
    words = [w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+", key)]
    if _ROUTE.search(text[max(0, found.start() - 60):found.start()] + found[1]):
        return False
    if key == "specificationsOptions" and _BADGES.match(text, found.end()):
        return False
    return not said_elsewhere(key) and not _SETTING.search(key) and not any(_THEIRS.fullmatch(w) for w in words)


def _after(text, start, level, mark, left):
    """The work that is left after the list or object that opens before `start`, or less than none when it has a second
    entry. One that never ends may have one.

    `mark` is the quote around the list's own name, and `level` how many backslashes stand before it, when all of this is
    itself inside a string. A bare quote ends that string: the data goes on in the next one."""
    depth, quote, at = 0, None, start
    for m in _TOKEN.finditer(text, start):
        left -= 20 + m.end() - at
        at = m.end()
        if left < 0:
            return left
        if m[2]:
            if m[2] == mark and len(m[1]) < level:
                return -1
            if len(m[1]) % (2 * level + 2) == level and quote in (None, m[2]):
                quote = None if quote else m[2]
        elif quote:
            continue
        elif m[0] == ",":
            if not depth and text[at:at + 40].lstrip()[:1] not in _ENDS:
                return -1
        elif m[0] in _ENDS:
            depth -= 1
            if depth < 0:
                return left
        else:
            depth += 1
    return -1
