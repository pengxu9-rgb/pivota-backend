"""Veto conflicting SHOPLINE declarations without executing storefront JavaScript."""
import json
import re

from services.payment_orchestration.storefront_contract import VerificationError
from services.payment_orchestration.theme_declarations import Declarations

_PROTECTED = frozenset({
    "customerCountry", "currency", "designMode", "customer", "isLogin",
    "handle", "storeId", "merchantId", "uri", "routes",
})
_THEME = Declarations(("Shopline",))


def writes(text, *, extra_fields=()):
    for field, simple, offset in _THEME.writes(text):
        if not field or field in _PROTECTED or field in extra_fields:
            yield field, simple, offset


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
