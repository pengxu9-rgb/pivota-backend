"""Veto conflicting SHOPLINE declarations without executing storefront JavaScript."""
import json
import re

from services.payment_orchestration.storefront_contract import VerificationError

_PROTECTED = frozenset({
    "customerCountry", "currency", "designMode", "customer", "isLogin",
    "handle", "storeId", "merchantId", "uri", "routes",
})
# Consume the whole path even for a read. A write to Shopline["uri"].domain
# changes the URI, irrespective of the spelling of the subsequent members.
_PATH = re.compile(r"""
    (?:\bShopline\b | \[\s*(?P<q>["'\x60])Shopline(?P=q)\s*\])
    (?:
        \s*(?: \.\s*(?P<dot>\w+) | \[(?P<bracket>[^\[\]]*)\] )
        (?P<nested>(?:\s*(?:\.\s*\w+|\[[^\[\]]*\]))*)
    )?
""", re.VERBOSE)
_KEY = re.compile(r"""(["'\x60])(\w+)\1""")
_ASSIGN = re.compile(r"\s*(\|\|=|&&=|\?\?=|\+=|-=|=(?![=>]))")


def writes(text):
    """Yield the protected field, simple-assignment flag and offset of its value."""
    for path in _PATH.finditer(text):
        op = _ASSIGN.match(text, path.end())
        if not op:
            continue
        field = path["dot"]
        if path["bracket"] is not None:
            key = _KEY.fullmatch(path["bracket"].strip())
            # Never evaluate computed keys. They cannot establish a safe cart.
            field = key[2] if key else ""
        if not field or field in _PROTECTED:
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
