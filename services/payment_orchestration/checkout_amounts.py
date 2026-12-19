"""Reading the amounts a checkout's confirm card (and the setup answer's prose) shows. Pure: no I/O, no logs.

The A2A rail's checkout step confirms a merchant checkout only when this says the setup's answer shows no
amount it cannot verify against the approval ceiling (services/payment_orchestration/a2a_rail_worker.
_checkout_confirm). The ceiling is the approved quote before any discount (a2a_rail_worker.checkout_ceiling).
It is shared by the worker (cards, `confirm_card_refused`) and the transport (the answer's text parts,
`text_refused`, read inside a2a_rail so that no prose leaves it).

THE CARD: A STRICT ALLOWLIST THAT FAILS CLOSED. The token is minted for exactly the ceiling and the scheme
enforces that amount (a2a_rail_worker._start_token): that cap is the primary control. This scan is the
second one, and it does not try to understand arbitrary receipts. Two rules:

  RULE 1. A card with nothing MONEY-LIKE proceeds; the token cap decides. A value is money-like when it is
    (a) a JSON number leaf anywhere (int or float; a boolean is not a number; any other non-JSON leaf type
        counts as a number);
    (b) a string leaf, or a KEY, holding a currency or amount pattern: a currency symbol (any Unicode Sc
        character: $, €, ＄, ...) next to a digit; an ISO-4217 code (`_ISO_4217`, in upper case, or `usd`
        in any case) as a whole word next to a digit; or digits with a decimal point and exactly two
        fraction digits ("40.00", "1,234.56"). All after NFKC, with invisible format characters removed;
    (c) a string leaf (not empty) whose OWN key holds a money word (`_MONEY_KEY_WORDS`, a substring of the
        key folded to lower-case letters and digits: "shipping_cost", "TotalPrice", "feeAmount", but also
        "feedback" and "summary": fail closed). A list item's own key is the list's key. An OBJECT under a
        money word ("shipping" holding the buyer's address) is not itself money: its leaves are judged by
        (a)-(c). Booleans, None and empty strings are never money-like.
    (b) also counts (P1-K) a string leaf that the prose rule (KEEP) itself reads as an amount (`_prose_amounts`:
        a total word within three words before a number, or a currency mark next to it: "Your total is 999",
        "You will pay 999"), a plural currency word next to a number or a lower-case eur / gbp spaced from
        one ("999 dollars", "999 bucks", "999 eur"), a three-decimal or decimal-comma number ("999.000", "999,00", "1.234,56"), or
        any non-ASCII digit ("٩٩٩").
    A string that is JSON (or a Python literal) inside ("{...}", "[...]"), or base64 that decodes to one, is
    parsed and judged the same way. Card data that is not an object (a string, a list) is refused outright.
    RESIDUAL, accepted because the token cap is primary (the owner's decision: a known gap, the token cap the
    backstop): a bare digit string under a non-money key ({"x": "1500"}: cents as text?) is NOT money-like and
    proceeds. So do zip codes, phone numbers and a card's last four ("94303", "+15125550100", "4399"), which is
    why the line is drawn there. Also accepted and pinned as PROCEED (tests/test_a2a_rail_checkout.py,
    RULE_1_RESIDUAL): "999.5", "60.0", "1e3", "Rs 999", "nine hundred ninety-nine dollars" and "1 000" with a
    thin space, each under a plain key.

  RULE 2. A money-like card proceeds only when it is EXACTLY one of three named shapes (`_SHAPES`):
      S1 flat total          {total, currency}
      S2 canonical receipt   {line_items: [{quantity, price}], subtotal, total, currency; shipping, tax optional}
      S3 Shopify order JSON  {line_items: [{quantity, price; compare_at_price optional}], subtotal_price,
                              total_price, currency; shipping_lines: [{price}], total_tax, total_discounts
                              optional} (the field names of Shopify's REST Order resource: the shipping as
                              `shipping_lines`, the discount as `total_discounts`; no other spelling)
    beside, at the top level, only the known non-money keys of the measured confirm card (`_KNOWN_KEYS`:
    cardBrand, cardLast4, merchant, as strings; in S1 and S3 also `shipping` as the buyer's address object,
    whose keys are the address keys our setup sends, `ADDRESS_KEYS`, with string values). In S2 `shipping`
    is the shipping amount, so the address object cannot ride along. No known non-money value may itself be
    money-like. Matching is exact:
      - keys are spelled exactly as above: any other key, an alias, a case or separator variant ("Total",
        "grand_total", "subtotalPrice") is an unknown key, and so is a quantity outside its line;
      - an amount is a JSON number with at most two decimals, read as DOLLARS (a cents value read as
        dollars only reads larger, so that reading never lets more through), or a decimal string with
        exactly two fraction digits ("40.00"); never "$40.00", "40", "1500", "-5.00", "40.0", a list or an
        object; compare_at_price may also be null;
      - a quantity is a JSON integer >= 1; a line is an object with exactly its shape's keys; a list of
        lines (or of shipping lines) is not empty;
      - `currency` is "USD" (or "usd").
    The maths, in cents, for every shape: every amount <= the ceiling (but compare_at_price, below); the
    total <= the ceiling; the parts BEFORE any discount, sum(quantity x price) + shipping + tax, <= the ceiling
    (the ceiling is the approved quote before any discount: a discount not honoured at submit would charge
    them; in S2, which has no discount, the total covering its parts already holds this); the total >=
    sum(quantity x price) + shipping + tax - discounts; discounts >= 0 and <= sum(lines); S2: subtotal ==
    sum(lines); S3: subtotal_price == sum(lines) - total_discounts (Shopify's documented subtotal is after
    discounts, before shipping and tax; as subtotal_price is never negative, this also holds the discounts
    to at most the lines). EQUALITY, not >=, for the subtotal: a subtotal larger than its
    lines means lines we were not shown, a smaller one means lines it does not count; either way we cannot
    tell what is charged, and the cost is a false cancel before anything is submitted. compare_at_price is
    DISPLAY ONLY: type-checked like an amount (or null), never summed, never the total, never standing in
    for a price, and EXEMPT from the ceiling (a list price above what the buyer approved is not charged).
    Anything else is refused: an unknown key, a prose or "$"-marked money string, unexpected nesting, two
    totals, a quantity outside its line, another currency, an amount over the ceiling.

  A NEW SHAPE IS ADDED ONLY WITH A MEASURED CARD (the provider's real confirm card showing it, recorded
  with placeholder values in tests/test_a2a_rail_checkout.py) AND ITS OWN REVIEW. Never widen a shape, or
  the rule-1 definition, to make a card that was not measured proceed.

  Bounds: data deeper than CARD_SCAN_MAX_DEPTH or larger than CARD_SCAN_MAX_NODES is refused, never partly
  read. No positive ceiling: refused.

THE PROSE (`text_refused`): an amount-shaped number in the answer's text (next to a currency symbol, an
upper-case ISO code, `usd`, or within three words after a total word) must be USD, well formed, not
negative and within the ceiling.

Anything this cannot verify refuses: the purchase is then cancelled before its confirm, when nothing has
been submitted.
"""

from __future__ import annotations

import ast
import base64
import decimal
import json
import math
import os
import re
import unicodedata
from typing import Any, FrozenSet, Iterator, List, Mapping, Optional, Tuple

#: The card's data is depth 0; a leaf at depth 8 is read, at 9 refused. 2000 values are read, 2001 refused.
CARD_SCAN_MAX_DEPTH = 8
CARD_SCAN_MAX_NODES = 2000
#: A string longer than this that looks like JSON / a literal is not parsed: refused.
CARD_SCAN_MAX_JSON_CHARS = 20000

# ── rule 1: money-like ──────────────────────────────────────────────────────────────────────────

#: (c) Money words, matched as a substring of a key folded to [a-z0-9] (so "TotalPrice", "total_price" and
#: "total-price" all hold "total"). Fail closed: "feedback" holds "fee", "summary" holds "sum".
_MONEY_KEY_WORDS: FrozenSet[str] = frozenset({
    "total", "price", "amount", "amt", "cost", "fee", "tax", "vat", "gst", "hst", "pst", "duty", "duties",
    "charge", "discount", "saving", "coupon", "promo", "rebate", "voucher", "refund", "credit", "debit",
    "deposit", "shipping", "freight", "postage", "delivery", "handling", "tip", "gratuity", "insurance",
    "warranty", "donation", "gift", "pay", "due", "balance", "sum", "money", "cash", "cent", "dollar", "usd",
    "value", "net", "gross", "rate", "bill", "fare", "toll", "levy",
})
#: (b) The ISO-4217 alphabetic codes (with the fund, precious-metal and testing codes).
_ISO_4217: FrozenSet[str] = frozenset("""
AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BOV BRL BSD BTN BWP BYN BZD CAD
CDF CHE CHF CHW CLF CLP CNY COP COU CRC CUC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS
GIP GMD GNF GTQ GYD HKD HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT
LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MXV MYR MZN NAD NGN NIO NOK NPR NZD
OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SLL SOS SRD SSP STN SVC
SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD USN UYI UYU UYW UZS VED VES VND VUV WST XAF XAG XAU
XBA XBB XBC XBD XCD XCG XDR XOF XPD XPF XPT XSU XTS XUA XXX YER ZAR ZMW ZWG ZWL
""".split())
_CODES = "|".join(sorted(_ISO_4217)) + "|[Uu][Ss][Dd]"
#: A code as a whole word next to a digit ("USD 40", "40EUR", "usd40"). A currency symbol is read as "$".
_CODE_NEXT_TO_DIGIT_RE = re.compile(rf"(?<![^\W\d_])(?:{_CODES})\s*\d|\d\s*(?:{_CODES})(?![^\W\d_])")
_SYMBOL_NEXT_TO_DIGIT_RE = re.compile(r"\$\s*\d|\d\s*\$")
#: Digits, a decimal point, exactly two fraction digits ("40.00"; not "7.1.5", "1.234" or "7.10.2").
_TWO_DECIMALS_RE = re.compile(r"(?<![\d.])\d+\.\d{2}(?!\d|[.,]\d)")

# ── rule 2: the shapes ──────────────────────────────────────────────────────────────────────────

#: The address keys our setup sends (a2a_rail.CHECKOUT_SHIPPING_REQUIRED + CHECKOUT_SHIPPING_OPTIONAL; a
#: test pins the two equal). The measured confirm card echoes them under `shipping`.
ADDRESS_KEYS: FrozenSet[str] = frozenset({
    "email", "first_name", "last_name", "phone", "country", "address1", "address2", "city", "state", "zip_code",
})
#: The measured confirm card's own keys besides `shipping`, each a string.
_KNOWN_KEYS: FrozenSet[str] = frozenset({"cardBrand", "cardLast4", "merchant"})
_USD = frozenset({"USD", "usd"})
#: A decimal string amount: no sign, no symbol, no grouping, no leading zero, exactly two fraction digits.
_DECIMAL_STRING_RE = re.compile(r"^(?:0|[1-9][0-9]{0,8})\.[0-9]{2}\Z")
#: A JSON number above this many dollars is refused before it is read exactly.
_NUMBER_MAX = 10 ** 9


class _Refused(Exception):
    """Something on the card cannot be verified against the ceiling."""


def normalise(text: str) -> str:
    """NFKC, every invisible format character removed."""
    text = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf" and ch not in _EXTRA_INVISIBLE)


def _skeleton(text: str) -> str:
    """Lookalike letters mapped to Latin, accents dropped: what a key or word is meant to look like."""
    mapped = normalise(text).translate(_CONFUSABLES)
    return "".join(ch for ch in unicodedata.normalize("NFKD", mapped) if not unicodedata.combining(ch))


def _money_key(key: str) -> bool:
    """(c): the key, folded to lower-case letters and digits, holds a money word."""
    folded = re.sub(r"[^a-z0-9]+", "", _skeleton(key).lower())
    return any(word in folded for word in _MONEY_KEY_WORDS)


def _money_pattern(text: str) -> bool:
    """(b): a currency symbol or an ISO code next to a digit, or a two-decimal number."""
    text = "".join("$" if unicodedata.category(ch) == "Sc" else ch for ch in normalise(text))
    return bool(_SYMBOL_NEXT_TO_DIGIT_RE.search(text) or _CODE_NEXT_TO_DIGIT_RE.search(text)
                or _TWO_DECIMALS_RE.search(text))


#: (b, P1-K) A plural currency word next to a number ("999 dollars", "999bucks"), or a lower-case eur / gbp code
#: (usd is caught in any case above) SPACED from a number ("999 eur", "gbp 40"): never glued to one, so an email
#: or an id ("aud1@...", "eur2buy") is not money. Not "pound" ("30 pound bag") nor "Euro" ("Euro 24 Shop").
_PLURAL_CURRENCY_WORDS = "dollars|bucks|euros|cents"
_LOWER_CODES = "eur|gbp"
_CURRENCY_WORD_NEXT_TO_DIGIT_RE = re.compile(
    rf"(?<![^\W\d_])(?:{_PLURAL_CURRENCY_WORDS})\s*\d|\d\s*(?:{_PLURAL_CURRENCY_WORDS})(?![^\W\d_])"
    rf"|(?<![^\W\d_])(?:{_LOWER_CODES})\s+\d|\d\s+(?:{_LOWER_CODES})(?![^\W\d_])", re.IGNORECASE)
#: (b, P1-K) Three decimals ("999.000", "1.234") or a decimal comma ("999,00", "1.234,56").
_OTHER_DECIMAL_RE = re.compile(r"(?<![\d.,])\d+[.,]\d{3}(?!\d)|(?<![\d,])\d+(?:\.\d{3})*,\d{2}(?![\d,])")
#: A string that may be base64 (P3-v8-1): judged as embedded data only when it decodes to JSON / a literal.
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/_-]{16,}={0,2}\Z")


def _prose_money(text: str) -> bool:
    """(b, P1-K): what the prose rule (KEEP) itself reads as an amount (`_prose_amounts`: a total word or a
    currency mark next to a number), a plural currency word or a lower-case code next to a number, a three-decimal
    or decimal-comma number, or any non-ASCII digit."""
    text = normalise(text)
    if any(ch.isdigit() and not ch.isascii() for ch in text):
        return True
    if _CURRENCY_WORD_NEXT_TO_DIGIT_RE.search(text) or _OTHER_DECIMAL_RE.search(text):
        return True
    return next(_prose_amounts(text), None) is not None


def _decoded_base64(text: str) -> Optional[str]:
    """`text` decoded as base64 (standard or URL-safe) to UTF-8 text, or None."""
    if not _BASE64_RE.match(text) or len(text) > CARD_SCAN_MAX_JSON_CHARS:
        return None
    padded = text + "=" * (-len(text) % 4)
    for decode in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            return decode(padded.encode("ascii")).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            continue
    return None


def _parse_embedded(text: str) -> Optional[Any]:
    """JSON, or a Python literal, inside a string; None when it is neither."""
    for parse in (json.loads, ast.literal_eval):
        try:
            parsed = parse(text)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            continue
        if isinstance(parsed, (dict, list, tuple)):
            return parsed
    return None


class _Scan:
    """One card's rule-1 walk, bounded."""

    def __init__(self) -> None:
        self.nodes = 0

    def count(self, depth: int) -> None:
        self.nodes += 1
        if self.nodes > CARD_SCAN_MAX_NODES or depth > CARD_SCAN_MAX_DEPTH:
            raise _Refused("card too large to scan")

    def money_like(self, value: Any, depth: int = 0, key: Optional[str] = None) -> bool:
        """Rule 1 (module docstring). `key` is the value's own key (a list item's: the list's). Every value is
        visited (no early return), so the bounds hold whatever is found first."""
        self.count(depth)
        if isinstance(value, Mapping):
            found = False
            for child_key, child in value.items():
                name = str(child_key)
                found = self.money_like(child, depth + 1, name) | _money_pattern(name) | found
            return found
        if isinstance(value, (list, tuple)):
            found = False
            for child in value:
                found = self.money_like(child, depth + 1, key) | found
            return found
        if value is None or isinstance(value, bool):
            return False
        if isinstance(value, str):
            text = normalise(value).strip()
            if text[:1] in ("{", "["):
                if len(text) > CARD_SCAN_MAX_JSON_CHARS:
                    raise _Refused("embedded data too large to read")
                parsed = _parse_embedded(text)
                if parsed is not None:
                    return self.money_like(parsed, depth + 1, key)
            decoded = _decoded_base64(text)
            if decoded is not None and decoded.strip()[:1] in ("{", "["):
                parsed = _parse_embedded(decoded.strip())
                if parsed is not None:
                    return self.money_like(parsed, depth + 1, key)  # P3-v8-1: base64 JSON is embedded data
            if not text:
                return False
            return _money_pattern(text) or _prose_money(text) or (key is not None and _money_key(key))
        return True  # (a): a number, or any other non-JSON leaf


def money_like(data: Any) -> bool:
    """Rule 1: whether anything in `data` is money-like; raises `_Refused` past the bounds. Pure."""
    return _Scan().money_like(data)


def _amount(value: Any, ceiling: int, nullable: bool = False, capped: bool = True) -> int:
    """An amount in cents (module docstring, rule 2), at most the ceiling unless not `capped` (display only);
    raises `_Refused` otherwise."""
    if value is None and nullable:
        return 0
    if isinstance(value, bool):
        raise _Refused("a boolean amount")
    if isinstance(value, int):
        minor = value * 100
    elif isinstance(value, float):
        if not math.isfinite(value) or abs(value) > _NUMBER_MAX:
            raise _Refused("a number out of range")
        exact = decimal.Decimal(repr(value))
        if exact != exact.quantize(decimal.Decimal("0.01")):
            raise _Refused("more than two decimals")
        minor = int(exact * 100)
    elif isinstance(value, str) and _DECIMAL_STRING_RE.match(value):
        units, _, cents = value.partition(".")
        minor = int(units) * 100 + int(cents)
    else:
        raise _Refused("not a JSON number or a two-decimal string")
    if minor < 0:
        raise _Refused("a negative amount")
    if capped and minor > ceiling:
        raise _Refused("an amount above the ceiling")
    return minor


def stated_usd_total_minor(total: Any, currency: Any) -> Optional[int]:
    """A checkout RESULT's total in cents when it is S1's flat-total reading (rule 2): `currency` is exactly "USD"
    (or "usd") and `total` is a decimal string with exactly two fraction digits ("21.98") or a JSON float with at
    most two decimals. Else None. A JSON integer is NOT read here (unlike the confirm card, where reading cents as
    dollars only refuses more): a final total is stored, so an amount that could be cents or dollars is never
    guessed. The result reader's own marked spellings ("$21.98") stay in a2a_rail_worker.checkout_total_minor."""
    if not isinstance(currency, str) or currency not in _USD:
        return None
    if isinstance(total, bool) or isinstance(total, int):
        return None
    if not isinstance(total, (str, float)):
        return None
    try:
        return _amount(total, 0, capped=False)
    except _Refused:
        return None


def _quantity(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _Refused("a quantity that is not a whole number of at least 1")
    return value


def _lines(value: Any, optional: FrozenSet[str], ceiling: int) -> int:
    """sum(quantity x price) over a non-empty list of lines, each exactly {quantity, price} (+ `optional`,
    display-only amounts: type-checked, exempt from the ceiling, never summed)."""
    if not isinstance(value, list) or not value:
        raise _Refused("line items that are not a non-empty list")
    total = 0
    for line in value:
        if not isinstance(line, Mapping) or not {"quantity", "price"} <= set(line) <= {"quantity", "price"} | optional:
            raise _Refused("a line that is not exactly its shape")
        for key in optional & set(line):
            _amount(line[key], ceiling, nullable=True, capped=False)
        total += _quantity(line["quantity"]) * _amount(line["price"], ceiling)
    return total


def _shipping_lines(value: Any, ceiling: int) -> int:
    if not isinstance(value, list) or not value:
        raise _Refused("shipping lines that are not a non-empty list")
    total = 0
    for line in value:
        if not isinstance(line, Mapping) or set(line) != {"price"}:
            raise _Refused("a shipping line that is not exactly {price}")
        total += _amount(line["price"], ceiling)
    return total


def _known(card: Mapping[str, Any], address_shipping: bool) -> None:
    """The known non-money keys present: strings (`shipping`, where allowed: an object of address keys and
    strings), none of them money-like."""
    for key in _KNOWN_KEYS & set(card):
        if not isinstance(card[key], str) or _Scan().money_like(card[key], 1, key):
            raise _Refused("a known key that is not a plain string")
    if address_shipping and "shipping" in card:
        address = card["shipping"]
        if (not isinstance(address, Mapping) or not set(address) <= ADDRESS_KEYS
                or not all(isinstance(v, str) for v in address.values()) or _Scan().money_like(address, 1)):
            raise _Refused("a shipping value that is not the buyer's address")


def _usd(card: Mapping[str, Any]) -> None:
    if not isinstance(card.get("currency"), str) or card["currency"] not in _USD:
        raise _Refused("a currency other than USD")


def _s1(card: Mapping[str, Any], ceiling: int) -> None:
    """S1: {total, currency}."""
    _known(card, address_shipping=True)
    _usd(card)
    _amount(card["total"], ceiling)


def _s2(card: Mapping[str, Any], ceiling: int) -> None:
    """S2: {line_items: [{quantity, price}], subtotal, total, currency; shipping, tax optional}."""
    _known(card, address_shipping=False)
    _usd(card)
    lines = _lines(card["line_items"], frozenset(), ceiling)
    subtotal = _amount(card["subtotal"], ceiling)
    shipping = _amount(card["shipping"], ceiling) if "shipping" in card else 0
    tax = _amount(card["tax"], ceiling) if "tax" in card else 0
    total = _amount(card["total"], ceiling)
    if subtotal != lines:
        raise _Refused("a subtotal that is not its lines")
    if total < lines + shipping + tax:
        raise _Refused("a total that does not cover its parts")


def _s3(card: Mapping[str, Any], ceiling: int) -> None:
    """S3, Shopify's REST Order fields: {line_items: [{quantity, price, compare_at_price?}], subtotal_price,
    total_price, currency; shipping_lines: [{price}], total_tax, total_discounts optional}."""
    _known(card, address_shipping=True)
    _usd(card)
    lines = _lines(card["line_items"], frozenset({"compare_at_price"}), ceiling)
    subtotal = _amount(card["subtotal_price"], ceiling)
    shipping = _shipping_lines(card["shipping_lines"], ceiling) if "shipping_lines" in card else 0
    tax = _amount(card["total_tax"], ceiling) if "total_tax" in card else 0
    discounts = _amount(card["total_discounts"], ceiling) if "total_discounts" in card else 0
    total = _amount(card["total_price"], ceiling)
    if lines + shipping + tax > ceiling:
        # P1-L: the ceiling is the approved quote BEFORE any discount. A discount the merchant does not honour at
        # submit (a code past its limit, expired, recomputed away) would charge the parts before it.
        raise _Refused("the parts before their discount above the ceiling")
    # discounts <= sum(lines) follows: subtotal_price is an amount (never negative) equal to their difference.
    if subtotal != lines - discounts:
        raise _Refused("a subtotal that is not its lines less the discounts")
    # A fee or a missing delivery charge can hide a lost offer inside the approval ceiling.
    # Protect the measured discounted shape without accepting any new payment response shape.
    if discounts and os.getenv("AGENPAZ_PROMOTION_CHECKOUT_ENABLED") == "1":
        if "shipping_lines" not in card or "total_tax" not in card or total != subtotal + shipping + tax:
            raise _Refused("discounted checkout lacks reconciled shipping, tax and total")
    if total < lines + shipping + tax - discounts:
        raise _Refused("a total that does not cover its parts")


#: (name, required keys, optional keys, check). A NEW SHAPE IS ADDED ONLY WITH A MEASURED CARD AND ITS OWN
#: REVIEW (module docstring).
_SHAPES = (
    ("S1", frozenset({"total", "currency"}), _KNOWN_KEYS | {"shipping"}, _s1),
    ("S2", frozenset({"line_items", "subtotal", "total", "currency"}), _KNOWN_KEYS | {"shipping", "tax"}, _s2),
    ("S3", frozenset({"line_items", "subtotal_price", "total_price", "currency"}),
     _KNOWN_KEYS | {"shipping", "shipping_lines", "total_tax", "total_discounts"}, _s3),
)


def matched_shape(data: Any, ceiling: int) -> Optional[str]:
    """The shape `data` is exactly, within `ceiling` (rule 2), or None. Pure."""
    if not isinstance(data, Mapping) or not all(isinstance(k, str) for k in data):
        return None
    keys = set(data)
    for name, required, optional, check in _SHAPES:
        if not required <= keys <= required | optional:
            continue
        try:
            check(data, ceiling)
        except (_Refused, RecursionError):
            continue
        return name
    return None


def confirm_card_refused(data: Any, ceiling: Any) -> bool:
    """True when the card must NOT be confirmed (module docstring). Pure."""
    if isinstance(ceiling, bool) or not isinstance(ceiling, int) or ceiling <= 0:
        return True
    if not isinstance(data, Mapping):
        return True  # P1-K: card data that is not an object (a string, a list) is never read as "nothing money-like"
    try:
        if not money_like(data):
            return False  # rule 1: nothing money-like; the token cap decides
    except (_Refused, RecursionError):
        return True
    return matched_shape(data, ceiling) is None  # rule 2


# ── a purchase in another currency than USD (no measured shape yet) ─────────────────────────────────────

#: The Han currency words. PREFIXED ones (港元, 港幣, 台幣, 新台幣, ...), 幣 / 币 alone and the colloquial 塊 / 块
#: ("330塊", "330塊錢") are money wherever they stand (FAILS CLOSED: "3塊蛋糕", three slices, reads as money too), and so
#: is 弗, the dollar in older Japanese and Chinese writing ("100弗", "100 弗", "二百弗"; FAILS CLOSED: 弗素 too).
#: BARE 円 / 圓 / 圆 / 元 and the Cantonese 蚊 may also begin a word or a place name, so a spaced one is NOT money only
#: before a known continuation (`_HAN_BARE_NOT_MONEY_AFTER`): 元朗, 元町, 円山町, 元麻布, 蚊帳, 蚊子街, 蚊香.
#: Any other Han character after it is money ("100 元整", "100 蚊一件"): a miss would let an amount through.
_HAN_PREFIXED_CURRENCY = r"(?:港|台|臺|新台|新臺)(?:円|圓|圆|元|幣|币)|幣|币|塊|块|弗"
_HAN_BARE_CURRENCY = r"(?:円|圓|圆|元|蚊)"
#: The second characters of the place names and words a spaced bare word begins (see above), and nothing else.
_HAN_BARE_NOT_MONEY_AFTER = r"[朗町山麻赤浅淺代住帳帐子香蟲虫]"
#: Han numerals ("二百", "一百", "兩千", "三萬").
_HAN_NUMERALS = r"[〇零一二三四五六七八九十百千萬万億亿兩两]"
#: A number followed by a currency word written in letters, not a symbol: "1,500円", "15,000원", "1万円", "1만원",
#: "100元", "100港元", "100港幣", "330台幣", "330新台幣", "100蚊". Glued to the number (only digits and grouping commas
#: between), whatever follows: "1500円送料".
_LETTER_CURRENCY_AFTER_DIGIT_RE = re.compile(
    r"\d[\d,]*(?:[万萬億亿千百만억천]\s?)?(?:" + _HAN_PREFIXED_CURRENCY + "|" + _HAN_BARE_CURRENCY + r"|원|엔)")
#: The same with a space before the word ("1500 円", "15000 원", "100 港元整"), unless a BARE word runs on into a place
#: name of its own script ("1-2 円山町", "1-2 元町", "2 元朗", "1 원효로": 円 / 元 then a Han character, 원 then a Hangul
#: syllable). A prefixed word is money whatever follows it ("100 港幣整", "100 台幣元").
_SPACED_LETTER_CURRENCY_RE = re.compile(
    r"\d[\d,]*\s+(?:[万萬億亿千百만억천]\s?)?(?:" + _HAN_PREFIXED_CURRENCY + "|" + _HAN_BARE_CURRENCY
    + r"(?!" + _HAN_BARE_NOT_MONEY_AFTER + r")|(?:원|엔)(?![\uac00-\ud7a3]))")
#: An amount written in Han numerals: before a currency word ("二百蚊", "一百元", "三千円", "兩百塊") or after a prefixed
#: one ("港幣一百元", "新台幣三百"). "一円" alone is the Japanese "throughout" (関東一円) and is not read.
_HAN_NUMERAL_AMOUNT_RE = re.compile(
    r"(?:(?!一円)" + _HAN_NUMERALS + r"+\s?(?:" + _HAN_PREFIXED_CURRENCY + "|" + _HAN_BARE_CURRENCY + r"))"
    r"|(?:(?:港|台|臺|新台|新臺)(?:円|圓|圆|元|幣|币)\s?" + _HAN_NUMERALS + r")")
#: ANOTHER COUNTRY'S CURRENCY WORD after a number, glued or spaced: one to four Han characters, then 元 / 圓 / 圆 / 圜 /
#: 幣 / 币 ("100美元", "100 韓元", "15000韓幣", "15000 韓圜", "100日元", "100人民幣", "100新加坡元", "100紐元"), and the
#: colloquial 美金 / 港紙 / 港纸 ("100美金", "100港紙"), and the Cantonese euro 歐羅 / 欧罗 ("100 歐羅"). Fails closed,
#: except the words in `_NOT_CURRENCY_WORDS`.
_OTHER_CURRENCY_WORD = (r"(?:[\u3400-\u9fff] ?){1,4}?(?:元|圓|圆|圜|幣|币|鎊|镑)|美金|美刀|港紙|港纸|歐羅|欧罗")
_OTHER_CURRENCY_AFTER_DIGIT_RE = re.compile(r"\d[\d,]*\s*(?P<word>" + _OTHER_CURRENCY_WORD + ")")
#: The same words BEFORE a number ("美金100", "港紙 100", "美元 100", "韓元15000").
_OTHER_CURRENCY_BEFORE_DIGIT_RE = re.compile(r"(?P<word>" + _OTHER_CURRENCY_WORD + r")[^\d\n]{0,3}\d")
#: The same words after an amount in Han numerals ("一百美元", "五千韓元").
_OTHER_CURRENCY_AFTER_HAN_NUMERAL_RE = re.compile(
    r"[〇零一二三四五六七八九十百千萬万億亿兩两]{1,12}\s?(?P<word>" + _OTHER_CURRENCY_WORD + ")")
#: Currency words in Hangul and katakana after a number ("100달러", "100 위안", "15000 원화", "100ドル", "100ウォン",
#: "100ユーロ"). Fails closed: "100불" (dollars, colloquially) too.
_KANA_HANGUL_CURRENCY_AFTER_DIGIT_RE = re.compile(
    r"\d[\d,]*\s*(?:달러|불|위안|원화|엔화|유로|파운드|ドル|ウォン|ユーロ|ポンド)")
#: Words that end like a currency word and are not one, by their last two characters: an apartment unit (3單元), a
#: dimension (2次元), a calendar era (公元2026, 紀元), "plural" (多元).
_NOT_CURRENCY_WORDS = frozenset({"單元", "单元", "次元", "公元", "紀元", "纪元", "多元"})
#: An amount in Hangul numerals before 원 ("만원", "만 원", "천원", "오만원", "삼만 오천 원", "만원이에요"): the run must hold
#: a magnitude (십 / 백 / 천 / 만 / 억), so 사원 (an employee) and 구원 are not read. Fails closed: 만원 (packed full) too.
#: BOUNDED (linear time): at most three runs of at most eight numerals; the magnitude is checked on the match
#: (`_hangul_won`), not by a lookahead that would rescan the tail from every position.
_HANGUL_NUMERAL_WON_RE = re.compile(
    r"(?<![\uac00-\ud7a3])[일이삼사오육칠팔구십백천만억]{1,8}(?: [일이삼사오육칠팔구십백천만억]{1,8}){0,2} ?원")
_HANGUL_MAGNITUDES = frozenset("십백천만억")


def _hangul_won(normal: str) -> bool:
    return any(_HANGUL_MAGNITUDES & set(m.group(0)) for m in _HANGUL_NUMERAL_WON_RE.finditer(normal))


#: Yen in kana after a number ("1500 えん", "1500えん"); not えんぴつ (a pencil).
_KANA_YEN_AFTER_DIGIT_RE = re.compile(r"\d[\d,]*\s*えん(?!ぴつ)")


def _other_currency_word(normal: str) -> bool:
    """Whether `normal` has another country's currency word next to a number or a Han-numeral amount (the three
    patterns above), other than the words in `_NOT_CURRENCY_WORDS`."""
    for pattern in (_OTHER_CURRENCY_AFTER_DIGIT_RE, _OTHER_CURRENCY_BEFORE_DIGIT_RE, _OTHER_CURRENCY_AFTER_HAN_NUMERAL_RE):
        for match in pattern.finditer(normal):
            if match.group("word").replace(" ", "")[-2:] not in _NOT_CURRENCY_WORDS:
                return True
    return False


#: Taiwan's "NT" before a number ("NT 330", "NT330"), upper case only. Not an Australian Northern Territory postcode
#: ("Darwin NT 0800": NT then 08 and two digits).
_NT_BEFORE_DIGIT_RE = re.compile(r"(?<![A-Za-z])NT\s*(?!08\d\d(?!\d))\d")
#: "nt" in any case, as a whole word, before a number ("nt 330", "Nt330") or after one ("100 nt", "330NT"). Not an
#: Australian Northern Territory postcode on either side ("nt 0800", "0800 NT": exactly 08 and two digits).
_NT_ANY_CASE_NEXT_TO_DIGIT_RE = re.compile(
    r"(?<![A-Za-z])nt\s*(?!08\d\d(?!\d))\d|(?<![\d,])(?!08\d\d(?![\d,]))\d[\d,]*\s*nt(?![A-Za-z])", re.IGNORECASE)
#: A prefixed Han currency word BEFORE a number: "港幣 100", "新台幣330", "港元$100".
_HAN_CURRENCY_BEFORE_DIGIT_RE = re.compile(r"(?:港|台|臺|新台|新臺)(?:円|圓|圆|元|幣|币)[^\d\n]{0,3}\d")
#: The codes of the rail's markets (and NTD, Taiwan's common spelling) in ANY case, as a whole word next to a number:
#: "100 hkd", "NTD 330", "330 ntd". Only these: every ISO code in any case would read "2 all" or "3 top" as money.
_MARKET_CODE_ANY_CASE_NEXT_TO_DIGIT_RE = re.compile(
    r"(?<![A-Za-z])(?:usd|cad|aud|nzd|sgd|jpy|krw|twd|ntd|hkd)\s*\d|\d\s*(?:usd|cad|aud|nzd|sgd|jpy|krw|twd|ntd|hkd)(?![A-Za-z])",
    re.IGNORECASE)
#: A number, then up to two words, then a currency word in Latin letters: "1500 yen", "15000 won", "15 Canadian
#: dollars", "20 NZ dollars". Whole words only ("15 entries" is not "en").
_LATIN_CURRENCY_WORD_AFTER_DIGIT_RE = re.compile(
    r"\d[\d,.]*\s*(?:[A-Za-z]+\s+){0,2}(?:dollars?|bucks|cents?|yen|won|yuan|renminbi|rmb|en)(?![A-Za-z])",
    re.IGNORECASE)
#: Total words, English and CJK, before a number within a few characters: "合計 1500", "総額1500", "お会計は1500です",
#: "총액 15000", "Order value 1500", "amount: 1500".
_TOTAL_WORDS_ANY = (
    "合計", "合计", "總計", "总计", "総額", "总额", "總額", "会計", "會計", "金額", "金额", "価格", "价格", "價格", "料金",
    "代金", "小計", "小计", "支払", "支付", "付款", "应付", "應付", "총액", "합계", "금액", "결제", "가격", "소계",
    "總數", "总数", "收費", "收费", "運費", "运费",
)
_TOTAL_WORD_BEFORE_DIGIT_RE = re.compile(
    r"(?:(?<![A-Za-z])(?:total|subtotal|amount|price|due|balance|sum|cost|charge|charged|pay|paid|payable|owe|owed|fee|"
    r"fees|value|grand)(?![A-Za-z])|" + "|".join(_TOTAL_WORDS_ANY) + r")[^\d\n]{0,12}\d",
    re.IGNORECASE)


#: BOUNDED SCANS outside USD (fails closed): the longest text part `text_amount_shaped` reads, and the most text one
#: answer's parts may hold in all (a2a_rail._text_parts_refused); longer is refused unread. Some readers here (the
#: prose rule's) are not linear, and one provider answer may be 1 MiB: these caps keep a scan to a fraction of a second.
TEXT_SCAN_MAX_CHARS = 2000
TEXT_SCAN_MAX_TOTAL_CHARS = 8000


def text_amount_shaped(text: Any) -> bool:
    """For a purchase in a currency other than USD: whether `text` shows anything that may be an amount, in ANY
    currency or spelling. There is no measured non-USD confirm card or prose yet, so no amount in it can be
    verified against the ceiling: the caller refuses on any. That is a currency mark or ISO code next to a
    number, a two- or three-decimal or decimal-comma number, a plural currency word, a non-ASCII digit
    (`_money_pattern`, `_prose_money`); a number followed by 円 / 원 / 元 / 港幣 / 台幣 / 蚊 / 塊 (glued, or spaced unless
    a bare 円 / 元 / 蚊 / 원 begins a known place name or word), or by yen / won / yuan / dollars, up to two words later;
    港幣 / 新台幣 before a number; an amount in Han numerals ("二百蚊", "港幣一百元"); a market's code in any case
    ("100 hkd", "NTD 330"), "NT 330" or "100 nt"; or a total word, English or CJK, shortly before a number. Not an address, a postcode, a quantity or a date ("3丁目1-2", "〒150-0043",
    "Qty 2", "2026-11-27"). Pure; never raises."""
    if not isinstance(text, str) or not text:
        return False
    if len(text) > TEXT_SCAN_MAX_CHARS:
        # Fails closed, and bounds the scan: no text part this long is read (one provider answer may be 1 MiB).
        return True
    try:
        normal = normalise(text)
        return bool(_money_pattern(normal) or _prose_money(normal) or _LETTER_CURRENCY_AFTER_DIGIT_RE.search(normal)
                    or _SPACED_LETTER_CURRENCY_RE.search(normal) or _LATIN_CURRENCY_WORD_AFTER_DIGIT_RE.search(normal)
                    or _TOTAL_WORD_BEFORE_DIGIT_RE.search(normal) or _HAN_CURRENCY_BEFORE_DIGIT_RE.search(normal)
                    or _MARKET_CODE_ANY_CASE_NEXT_TO_DIGIT_RE.search(normal) or _HAN_NUMERAL_AMOUNT_RE.search(normal)
                    or _NT_BEFORE_DIGIT_RE.search(normal) or _NT_ANY_CASE_NEXT_TO_DIGIT_RE.search(normal)
                    or _other_currency_word(normal)
                    or _hangul_won(normal) or _KANA_YEN_AFTER_DIGIT_RE.search(normal)
                    or _KANA_HANGUL_CURRENCY_AFTER_DIGIT_RE.search(normal))
    except Exception:  # noqa: BLE001 - unreadable text is refused
        return True


def _amount_shaped_anywhere(data: Any, depth: int = 0) -> bool:
    """Whether any string, any key, or any `key value` pair in `data` is `text_amount_shaped` (bounded): a
    {"合計": "1500"} reads as "合計 1500"."""
    if depth > CARD_SCAN_MAX_DEPTH:
        return True
    if isinstance(data, str):
        return text_amount_shaped(data)
    if isinstance(data, Mapping):
        for key, value in data.items():
            if text_amount_shaped(str(key)):
                return True
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                if text_amount_shaped(f"{key} {value}"):
                    return True
            elif _amount_shaped_anywhere(value, depth + 1):
                return True
        return False
    if isinstance(data, (list, tuple)):
        return any(_amount_shaped_anywhere(v, depth + 1) for v in data)
    return False


#: BOUNDED SCANS outside USD (fails closed): the most JSON characters ALL the cards of one answer may hold together.
#: Each card has its own cap (CARD_SCAN_MAX_JSON_CHARS); without this one, an answer of many cards just under it would
#: be read whole.
CARDS_SCAN_MAX_TOTAL_JSON_CHARS = 40000


def cards_refused_outside_usd(datas: Any) -> bool:
    """For a purchase in a currency other than USD: True when there is no card, when the cards together hold more than
    CARDS_SCAN_MAX_TOTAL_JSON_CHARS (refused unread: their sizes are measured before any is scanned), or when any card
    is `confirm_card_refused_outside_usd`. Pure; never raises."""
    try:
        datas = list(datas or [])
        if not datas:
            return True
        total = 0
        for data in datas:
            total += len(json.dumps(data, default=str, ensure_ascii=False))
            if total > CARDS_SCAN_MAX_TOTAL_JSON_CHARS:
                return True
        return any(confirm_card_refused_outside_usd(data) for data in datas)
    except Exception:  # noqa: BLE001 - unreadable cards are refused
        return True


def confirm_card_refused_outside_usd(data: Any) -> bool:
    """For a purchase in a currency other than USD: True unless the card shows NOTHING money-like (rule 1, plus
    anything `text_amount_shaped` in a string, a key or a `key value` pair). No rule-2 shape is accepted: none has
    been measured in another currency, so a card with any amount is refused, whatever its `currency` says. Pure."""
    if not isinstance(data, Mapping):
        return True
    try:
        if len(json.dumps(data, default=str, ensure_ascii=False)) > CARD_SCAN_MAX_JSON_CHARS:
            return True  # bounded scan (fails closed): a card this large is refused unread
        return money_like(data) or _amount_shaped_anywhere(data)
    except (_Refused, RecursionError):
        return True


# ── the prose (`text_refused`) ──────────────────────────────────────────────────────────────────

#: Words that make a nearby number in the answer's prose an amount.
_TOTAL_WORDS = frozenset({
    "total", "subtotal", "amount", "price", "due", "balance", "sum", "cost", "charge", "charged", "pay", "paid",
    "payable", "owe", "owed", "fee",
})
#: Currency words and codes (lower case). Next to an amount-shaped number any of them but `usd` is a
#: currency we do not read. Only an UPPER-CASE three-letter code makes a number amount-shaped (so "Euro 24
#: Shop", "Gel Pen 12 pack", "30 pound bag" are not amounts).
_CURRENCY_WORDS = frozenset({
    "eur", "gbp", "cad", "aud", "nzd", "jpy", "cny", "hkd", "sgd", "inr", "mxn", "chf", "sek", "nok", "dkk",
    "brl", "krw", "zar", "twd", "thb", "myr", "idr", "php", "pln", "czk", "huf", "ils", "aed", "sar", "try",
    "rub", "ars", "clp", "cop", "pen", "vnd", "euro", "euros", "pound", "pounds", "yen", "yuan", "rupee",
    "rupees", "rs", "peso", "pesos", "dollar", "dollars", "cent", "cents", "bucks", "usd",
})
#: Lookalike letters (Cyrillic, Greek) mapped to the Latin letter they imitate.
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "к": "k", "м": "m", "т": "t",
    "в": "b", "н": "h", "і": "i", "ј": "j", "ѕ": "s", "ԁ": "d", "ɡ": "g", "ո": "n", "ս": "u",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T",
    "Х": "X", "У": "Y", "Ѕ": "S", "І": "I", "Ј": "J",
    "ο": "o", "α": "a", "ρ": "p", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "τ": "t", "υ": "u", "χ": "x",
    "Ο": "O", "Α": "A", "Ε": "E", "Κ": "K", "Μ": "M", "Ν": "N", "Ρ": "P", "Τ": "T", "Χ": "X", "Υ": "Y",
    "Ζ": "Z", "Β": "B", "Η": "H", "Ι": "I",
})
_EXTRA_INVISIBLE = frozenset({"͏", "᠎", "ᅟ", "ᅠ", "ㅤ"})

_NUMBER_TOKEN_RE = re.compile(r"[0-9][0-9.,]*")
_STRICT_AMOUNT_RE = re.compile(r"^(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,9})(?:\.[0-9]{2})?\Z")
_LEFT_WORD_RE = re.compile(r"([^\W\d_]+)[ .:]{0,2}\Z")
_RIGHT_WORD_RE = re.compile(r"^[ .:]{0,2}([^\W\d_]+)")
_LEFT_DOLLAR_RE = re.compile(r"(?:(?<![^\W\d_])|(?<=[Uu][Ss]))\$(\s*)\Z")
_LEFT_FOREIGN_DOLLAR_RE = re.compile(r"([^\W\d_]{1,3})\$\s*\Z")
_RIGHT_FOREIGN_DOLLAR_RE = re.compile(r"^\s*([^\W\d_]{1,3})\$")
_LEFT_NEGATIVE_RE = re.compile(r"(?:-|\(|−)\s?(?:[Uu][Ss])?\$?\s*(?:[Uu][Ss][Dd]\s?)?\Z")
_PROSE_WORD_RE = re.compile(r"[^\W\d_]+")
#: The prose before a number read for a total-word: this many characters, its last three words.
_PROSE_WINDOW_CHARS = 40
_PROSE_WINDOW_WORDS = 3


def _total_word_before(text: str, start: int) -> bool:
    words = _PROSE_WORD_RE.findall(text[max(0, start - _PROSE_WINDOW_CHARS):start])[-_PROSE_WINDOW_WORDS:]
    return any(_skeleton(w).lower() in _TOTAL_WORDS for w in words)


def _prose_amounts(text: str) -> Iterator[Tuple[str, str, str, List[str], List[str], bool, Any, Any, bool]]:
    """THE prose rule's amount-shape test: each number in (normalised) `text` that is amount-shaped (next to a
    currency symbol, an upper-case ISO code or `usd`, a dollar sign, or within three words after a total word),
    as (token, left, right, raw_words, words, symbol, dollar, foreign_dollar, marked). Shared by `_prose_check`
    and the card scan's rule 1, so the two never disagree on what an amount looks like."""
    for match in _NUMBER_TOKEN_RE.finditer(text):
        token = match.group(0).rstrip(".,")
        start, end = match.start(), match.start() + len(token)
        left, right = text[:start], text[end:]
        near = text[max(0, start - 4):start] + right[:4]
        symbol = any(ch != "$" and unicodedata.category(ch) == "Sc" for ch in near)
        dollar = _LEFT_DOLLAR_RE.search(left)
        foreign_dollar = _LEFT_FOREIGN_DOLLAR_RE.search(left) or _RIGHT_FOREIGN_DOLLAR_RE.search(right)
        raw_words = [m.group(1) for m in (_LEFT_WORD_RE.search(left), _RIGHT_WORD_RE.search(right)) if m]
        words = [_skeleton(w).lower() for w in raw_words]
        marked = dollar is not None or "usd" in words
        amount_shaped = (
            symbol or marked or foreign_dollar is not None
            or any(_skeleton(w).isupper() and len(w) == 3 and _skeleton(w).lower() in _CURRENCY_WORDS
                   for w in raw_words)
            or any(w in _TOTAL_WORDS for w in words) or _total_word_before(text, start)
        )
        if amount_shaped:
            yield token, left, right, raw_words, words, symbol, dollar, foreign_dollar, marked


def _prose_check(raw: str, ceiling: int) -> None:
    """Raises `_Refused` for an amount-shaped number in prose that is not a USD amount within `ceiling`."""
    text = normalise(raw)
    if any(ch.isdigit() and not ch.isascii() for ch in text):
        raise _Refused("a non-ASCII digit")
    for token, left, right, raw_words, words, symbol, dollar, foreign_dollar, marked in _prose_amounts(text):
        if symbol:
            raise _Refused("another currency symbol")
        if foreign_dollar is not None and _skeleton(foreign_dollar.group(1)).lower() != "us":
            raise _Refused("another country's dollar")
        if foreign_dollar is not None and any(not ch.isascii() for ch in foreign_dollar.group(1)):
            raise _Refused("a lookalike currency mark")
        if any(not ch.isascii() for ch in "".join(raw_words)):
            raise _Refused("non-Latin letters next to an amount")
        if any(w in _CURRENCY_WORDS and w != "usd" for w in words):
            raise _Refused("another currency word")
        if not marked:
            raise _Refused("an amount with no USD mark")
        if dollar is not None and len(dollar.group(1)) > 1:
            raise _Refused("a loosely spaced amount")
        if right[:1] in ("e", "E") or not _STRICT_AMOUNT_RE.match(token):
            raise _Refused("a malformed amount")
        units, _, cents = token.partition(".")
        minor = int(units.replace(",", "")) * 100 + int(cents or 0)
        if _LEFT_NEGATIVE_RE.search(left) is not None:
            raise _Refused("a negative amount")
        if minor > ceiling:
            raise _Refused("an amount above the ceiling")


def text_refused(text: Any, ceiling: Any) -> bool:
    """True when prose (a text part of the setup answer) shows an amount-shaped number we cannot verify
    against `ceiling`: "$999.00", "Total 999.00", "You will pay 999.00", "€40" refuse; "card ending 3478"
    does not. Pure; the text is not kept."""
    if isinstance(ceiling, bool) or not isinstance(ceiling, int) or ceiling <= 0:
        return True
    if not isinstance(text, str):
        return False
    try:
        _prose_check(text, ceiling)
    except (_Refused, RecursionError):
        return True
    return False
