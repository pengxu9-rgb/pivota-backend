"""Veto conflicting SHOPLINE declarations without executing storefront JavaScript."""
import json
import re
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from services.payment_orchestration import shoplazza_identity
from services.payment_orchestration.storefront_contract import VerificationError
from services.payment_orchestration.theme_declarations import Declarations

_PROTECTED = frozenset({
    "customerCountry", "currency", "designMode", "customer", "isLogin",
    "handle", "storeId", "merchantId", "uri", "routes",
})
_THEME = Declarations(("Shopline",))


def check_record(record, parent, variant, *, store=None, html=False):
    """Additional fields may corroborate, never override, the authoritative proof."""
    for key, value in record.items():
        field = shoplazza_identity.field_name(key)
        if html:
            field = field.removeprefix("data")
        shoplazza_identity.require_market(field, value)
        if field in {"variantid", "selectedvariantid", "skuid", "selectedskuid"}:
            expected = variant
        elif field in {"productid", "parentid", "parentproductid", "productseq"}:
            expected = parent
        elif field in {"storeid", "merchantid", "ownerid", "sellerid", "shopid"}:
            expected = store
        else:
            continue
        if expected is None or value != expected:
            raise VerificationError("variant_mismatch")


def check_links(url, links, variant):
    """Resolve references only for comparison. Never fetch an embedded URL."""
    target = urlsplit(url)
    for link in links:
        ref = urlsplit(urljoin(url, link))
        if ref.hostname != target.hostname or unquote(ref.path).rstrip("/") != target.path:
            continue
        seen = set()
        for key, value in parse_qsl(ref.query, keep_blank_values=True, max_num_fields=100):
            field = shoplazza_identity.field_name(key)
            if field in {"sku", "skuid", "variant", "variantid", "selectedvariantid"}:
                if value != variant or field in seen:
                    raise VerificationError("variant_mismatch")
                seen.add(field)


def writes(text, *, extra_fields=()):
    for field, simple, offset in _THEME.writes(text):
        name = shoplazza_identity.field_name(field or "")
        if (not field or field in _PROTECTED or field in extra_fields or shoplazza_identity.market_field(name)
                or name in {"shopid", "ownerid", "sellerid", "storeid", "merchantid"}):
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
