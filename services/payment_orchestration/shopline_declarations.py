"""Veto conflicting SHOPLINE declarations without executing storefront JavaScript."""
import json
import re

from services.payment_orchestration.storefront_contract import VerificationError

_PROTECTED = frozenset({
    "customerCountry", "currency", "designMode", "customer", "isLogin",
    "handle", "storeId", "merchantId", "uri", "routes",
})
# Treat comments as whitespace only between tokens in a declaration. Stripping
# them from the document would corrupt strings such as "https://..." and move
# the literal offsets. Never backtrack into a comment to find another token.
_GAP = r"(?:\s|//[^\r\n\u2028\u2029]*|/\*(?s:.*?)\*/)*+"
# Grouping does not break a reference. After the root and each member, look
# past closing parentheses for the next selector or assignment. Keep the
# original text intact so literal checks still use the correct value offset.
_AFTER = rf"{_GAP}(?:\){_GAP})*+"
_ROOT = rf"""(?:\bShopline\b|\[{_GAP}(?P<q>["'\x60])Shopline(?P=q){_GAP}\])"""
_MUTATOR = r"(?:assign|defineProperty|defineProperties|set|deleteProperty|setPrototypeOf)"
# Only the target is mutated. Object.assign({}, Shopline) is a read. Even a
# literal-looking patch can contain getters or spreads, so never evaluate it.
_MUTATES_THEME = re.compile(rf"""
    \b(?:Object|Reflect){_AFTER}
    (?:\.{_GAP}{_MUTATOR}|\[{_GAP}["'\x60]{_MUTATOR}["'\x60]{_GAP}\])
    {_AFTER}\({_GAP}(?:\({_GAP})*
    (?:(?:window|self|globalThis){_AFTER}(?:\.{_GAP})?)?{_ROOT}
""", re.VERBOSE)

# Consume the whole path even for a read. A write to Shopline["uri"].domain
# changes the URI, irrespective of the spelling of the subsequent members.
_PATH = re.compile(rf"""
    {_ROOT}{_AFTER}
    (?:
        (?: \.{_GAP}(?P<dot>\w+) | \[(?P<bracket>[^\[\]]*)\] ){_AFTER}
        (?P<nested>(?:(?:\.{_GAP}\w+|\[[^\[\]]*\]){_AFTER})*)
    )?
""", re.VERBOSE)
_KEY = re.compile(rf"""{_GAP}(["'\x60])(\w+)\1{_GAP}""")
_ASSIGN = re.compile(r"(\|\|=|&&=|\?\?=|\+=|-=|=(?![=>]))")


def writes(text, *, extra_fields=()):
    """Yield the protected field, simple-assignment flag and offset of its value."""
    if _MUTATES_THEME.search(text):
        raise VerificationError("product_url_mismatch")
    for path in _PATH.finditer(text):
        op = _ASSIGN.match(text, path.end())
        if not op:
            continue
        field = path["dot"]
        if path["bracket"] is not None:
            key = _KEY.fullmatch(path["bracket"])
            # Never evaluate computed keys. They cannot establish a safe cart.
            field = key[2] if key else ""
        if not field or field in _PROTECTED or field in extra_fields:
            yield field, not path["nested"] and op[1] == "=", op.end()


def check_theme(text, *, preload_host=None):
    """A form has one authoritative JSON object. Preload has no trusted store ID."""
    if preload_host is None:
        declarations = text.replace("window.Shopline = window.Shopline || {};", "")
        # The HTML parser has already required a literal window.Shopline object.
        # No second root or protected member write may supersede that evidence.
        if [field for field, _, _ in writes(declarations)] != [None]:
            raise VerificationError("product_url_mismatch")
        return

    expected = {
        None: r"\{\s*\}",
        "customerCountry": '"US"',
        "currency": '"USD"',
        "designMode": "false",
        "isLogin": "false",
        "customer": "null",
        "handle": re.escape(json.dumps(preload_host.removesuffix(".myshopline.com"))),
    }
    seen = set()
    for field, simple, offset in writes(text):
        # The host corroborates a handle but cannot corroborate a numeric store ID.
        if (not simple or field not in expected or field in seen or (field is None and seen)
                or not re.compile(r"\s*" + expected[field] + r"\s*;").match(text, offset)):
            if field in ("customerCountry", "currency", "designMode", None):
                raise VerificationError("price_unverified")
            raise VerificationError("product_url_mismatch")
        seen.add(field)
