"""Shared contract for a single verified storefront item. Never normalize the store's identifier."""
import re
import secrets

from services.reap_agentic_purchase import PurchaseRefused


ITEM_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
HTML_LIMIT = 2 * 1024 * 1024
VERIFICATION_REASONS = frozenset({
    "store_timeout", "store_response_invalid", "store_response_too_large", "store_response_stale",
    "product_metadata_invalid", "product_ambiguous", "product_url_mismatch", "variant_mismatch",
    "out_of_stock", "price_unverified", "payment_method_unsupported", "checkout_unverified", "checkout_disabled",
})


def native_id(value: object) -> bool:
    """Shopify variants, WooCommerce Store API IDs and BigCommerce form product IDs."""
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None


def valid_item_id(value: object) -> bool:
    return (isinstance(value, str) and re.fullmatch(ITEM_ID_PATTERN, value) is not None
            and re.search(r"[A-Za-z1-9]", value) is not None)


def uncached() -> str:
    """A query no cache holds, for one more metered GET of the same page after cached answers. It is random and says
    nothing about the buyer. Every identity check still binds the page to the original URL."""
    return "?nocache=" + secrets.token_hex(8)


def without_key(raw: bytes, key: str) -> bytes:
    """Some stores repeat the requested address in the page. Our own random key is no part of the store's URL."""
    return raw.replace(key.encode(), b"")


class VerificationError(ValueError):
    """Internal parse failure. Only a fixed code may cross the agent boundary."""

    def __init__(self, code: str):
        if code not in VERIFICATION_REASONS:
            raise ValueError("unknown storefront verification code")
        self.code = code
        super().__init__(code)


def unique_pairs(pairs):
    """An item or price with two different spellings of the same JSON key is not proof."""
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise VerificationError("product_ambiguous")
    return doc


def unverified(code: str) -> PurchaseRefused:
    refusal = PurchaseRefused("row_variant_unverified")
    if code in VERIFICATION_REASONS:
        refusal.verification_reason = code
    return refusal
