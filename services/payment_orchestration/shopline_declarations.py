"""Veto conflicting SHOPLINE declarations without executing storefront JavaScript."""
import json
import re

from services.payment_orchestration.storefront_contract import VerificationError

_PROTECTED = frozenset({
    "customerCountry", "currency", "designMode", "customer", "isLogin",
    "handle", "storeId", "merchantId", "uri", "routes",
})
_MAX_DEPTH = 64
# Treat comments as whitespace only between tokens in a declaration. Stripping
# them from the document would corrupt strings such as "https://..." and move
# the literal offsets. Never backtrack into a comment to find another token.
_GAP = r"(?:\s|//[^\r\n\u2028\u2029]*|/\*(?s:.*?)\*/)*+"
# Grouping does not break a reference. After the root and each member, look
# past closing parentheses for the next selector or assignment. Keep the
# original text intact so literal checks still use the correct value offset.
_AFTER = rf"{_GAP}(?:\){_GAP})*+"
_REFERENCE_END = re.compile(_AFTER)
_ROOT = rf"""(?:\bShopline\b|\[{_GAP}(?P<q>["'\x60])Shopline(?P=q){_GAP}\])"""
_THEME = re.compile(_ROOT)
_OPTIONAL = rf"(?:\?\.{_GAP})?"
_MEMBER = re.compile(rf"(?:\??\.{_GAP}([\w$]+)|{_OPTIONAL}\[)")
_KEY = re.compile(rf"""{_GAP}(["'\x60])(\w+)\1{_GAP}""")
# Scan bracket contents without treating brackets inside strings or comments
# as delimiters. Computed keys are never evaluated, even when they look simple.
_TOKEN = re.compile(r"""
    [^\[\]"'\x60/]++ | \[ | \] | //[^\r\n\u2028\u2029]* | /\*.*?\*/ | /(?![/*])
    | (["'\x60]) (?: \\. | (?!\1)[^\\] )*+ \1
""", re.VERBOSE | re.DOTALL)
_ASSIGN = re.compile(r"(\+\+|--|(?:\|\||&&|\?\?|\*\*|>>>|>>|<<|[+*/%&|^-])=|=(?![=>]))")
_BUILTIN = re.compile(rf"""\b(?:Object|Reflect)\b|\[{_GAP}["'\x60](?:Object|Reflect)["'\x60]{_GAP}\]""")
_MUTATORS = {"assign", "defineProperty", "defineProperties", "set", "deleteProperty", "setPrototypeOf"}
_TARGET = re.compile(rf"""
    {_AFTER}{_OPTIONAL}\({_GAP}(?:\({_GAP})*
    (?:(?:window|self|globalThis){_AFTER}(?:\??\.{_GAP})?)?{_ROOT}
""", re.VERBOSE)


def _member(text, pos):
    """Return the next name and offset. Empty means computed, None ends the path."""
    pos = _REFERENCE_END.match(text, pos).end()
    member = _MEMBER.match(text, pos)
    if not member:
        return None, pos
    if member[1]:
        return member[1], member.end()
    start = member.end()
    pos = start
    depth = 1
    while depth:
        token = _TOKEN.match(text, pos)
        if depth > _MAX_DEPTH or not token:
            raise VerificationError("product_url_mismatch")
        if text[pos] == "[":
            depth += 1
        elif text[pos] == "]":
            depth -= 1
        pos = token.end()
    key = _KEY.fullmatch(text, start, pos - 1)
    return key[2] if key else "", pos


def writes(text, *, extra_fields=()):
    """Yield the protected field, simple-assignment flag and offset of its value."""
    # Only the first argument is a target. Copying from Shopline into {} is
    # safe, but a computed method invoked on the theme cannot prove a read.
    for builtin in _BUILTIN.finditer(text):
        method, end = _member(text, builtin.end())
        if (method == "" or method in _MUTATORS) and _TARGET.match(text, end):
            raise VerificationError("product_url_mismatch")
    for root in _THEME.finditer(text):
        field, end = _member(text, root.end())
        # Bound the path as well as the bracket depth. A path can contain
        # another Shopline reference which must be checked independently.
        depth = 0
        member = field
        while member is not None:
            depth += 1
            if depth > _MAX_DEPTH:
                raise VerificationError("product_url_mismatch")
            member, end = _member(text, end)
        op = _ASSIGN.match(text, end)
        if op and (not field or field in _PROTECTED or field in extra_fields):
            yield field, depth <= 1 and op[1] == "=", op.end()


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
