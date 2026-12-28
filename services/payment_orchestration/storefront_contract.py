"""Shared contract for a single verified storefront item. Never normalize the store's identifier."""
import contextlib
import logging
import re
import secrets

from services.reap_agentic_purchase import PurchaseRefused


ITEM_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
HTML_LIMIT = 2 * 1024 * 1024
VERIFICATION_REASONS = frozenset({
    "store_timeout", "store_access_denied", "store_response_invalid", "store_response_too_large", "store_response_stale",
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


def consistent_positive_stock(*records, catalog_availability=None):
    """Veto contradictory stock evidence without using optional fields to establish availability.

    Follow only explicit inventory records, never sibling variants or recommendations.
    """
    pending = list(records)
    while pending:
        state = pending.pop()
        if not isinstance(state, dict):
            return False
        pending.extend(state[k] for k in ("availability", "inventory", "commerce_facts_v1", "commerceFactsV1")
                       if k in state)
        if any(state.get(k, True) is not True for k in ("available", "available_for_sale", "availableForSale",
                                                       "in_stock", "inStock", "catalog_available")):
            return False
        # Shopify can accept backorders while availableForSale is true.
        # A supplied negative flag needs an explicit boolean all-clear.
        if any(state.get(k, False) is not False for k in ("currentlyNotInStock", "currently_not_in_stock")):
            return False
        for k in ("status", "stock_status", "stockStatus", "availability_status", "availabilityStatus"):
            if k not in state:
                continue
            # Only UCP handles delayed availability separately in _observations.
            if state is catalog_availability and k == "status":
                if state[k] not in ("in_stock", "low_stock", "backorder", "preorder"):
                    return False
            elif state[k] not in ("in_stock", "low_stock", "available", "active"):
                return False
        for k in ("available_quantity", "availableQuantity", "quantity_available", "quantityAvailable",
                  "inventory_quantity", "inventoryQuantity",
                  "stock_quantity", "stockQuantity", "quantity"):
            if k in state and (type(state[k]) is not int or state[k] < 1):
                return False
    return True


def verify_us_variant_evidence(vendor, *nodes):
    """A parent and every copy of its selection must agree before reporting a US offer."""
    for node in nodes:
        # A read can lack a publication flag. An explicit withdrawal or a redirect
        # invalidates this URL even if the page still carries a positive stock flag.
        if (node.get("published", True) is not True or node.get("redirect", False) is not False
                or any(node.get(key) not in (None, "") for key in ("redirect_url", "redirectUrl"))):
            raise VerificationError("product_metadata_invalid")
        if ("seller" in node or any(node[key] != vendor for key in ("vendor", "brand") if key in node)):
            raise VerificationError("product_ambiguous")
        for key in ("currency", "currencyCode", "currency_code", "priceCurrency", "price_currency"):
            if key in node and node[key] != "USD":
                raise VerificationError("price_unverified")
        if type(node["available"]) is not bool:
            raise VerificationError("product_metadata_invalid")
        if node["available"] and not consistent_positive_stock(node):
            raise VerificationError("out_of_stock")


def unique_pairs(pairs):
    """An item or price with two different spellings of the same JSON key is not proof."""
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise VerificationError("product_ambiguous")
    return doc


logger = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def noted(source: str, response):
    """Log why a store's answer was refused: our own reason and its status, never an address, a header or a word of it.
    WARNING, because production drops this logger's INFO."""
    try:
        yield
    except (VerificationError, PurchaseRefused) as exc:
        # An answer that only shows another platform is logged as that: the read may still go on.
        reason = getattr(exc, "noted", None) or getattr(exc, "code", None) or getattr(exc, "verification_reason", None)
        if reason:  # Without one it is a plain 404: a store that is simply not on this platform.
            logger.warning("agent_purchases: store_read source=%s status=%d reason=%s", source, response.status_code, reason)
        raise


def lacks(*fields: str) -> None:
    """Log which of our own named fields a store's product data has no value for. Never a value."""
    logger.warning("agent_purchases: product_data missing=%s", ",".join(fields))


def unverified(code: str) -> PurchaseRefused:
    refusal = PurchaseRefused("row_variant_unverified")
    if code in VERIFICATION_REASONS:
        refusal.verification_reason = code
    return refusal
