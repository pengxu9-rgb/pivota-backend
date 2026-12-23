"""How a stated price is read when an offer says more than one amount. Preparation asks its own strict parser first, and
this one only when that refuses (`storefront_links._offer_price`)."""
from datetime import datetime, timedelta, timezone
import re

from services.payment_orchestration import storefront_links
from services.payment_orchestration.storefront_contract import VerificationError


def _check(ok):
    if not ok:
        raise VerificationError("price_unverified")


def _valid_until(until):
    _check(isinstance(until, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|[+-](?:0[0-9]|1[0-4]):[0-5][0-9])?)?", until))
    try:
        cutoff = datetime.fromisoformat(until)
    except ValueError:
        raise VerificationError("price_unverified") from None
    now = datetime.now(timezone.utc)
    if len(until) == 10:
        _check(cutoff.date() >= now.date())
    else:
        # A local timestamp is safe only if still in the future in every zone.
        _check((cutoff if cutoff.tzinfo else cutoff.replace(tzinfo=timezone(timedelta(hours=14)))) > now)


def unit_price(offer: dict) -> int:
    """A second amount may corroborate an explicit unit price, never supply a sale price."""
    for key in ("priceValidUntil", "validThrough"):
        if key in offer:
            _valid_until(offer[key])
    # A second spelling can carry a conflicting amount, currency or unit.
    # Only the corroborated lowercase pricecurrency case is supported below.
    for key in offer:
        if key.lower().replace("_", "") in ("price", "currency", "pricecurrency", "pricespecification",
                                            "unittext", "unitcode", "priceunit", "minquantity",
                                            "eligiblequantity", "referencequantity"):
            _check(key in ("price", "priceCurrency", "pricecurrency", "priceSpecification"))
    _check(isinstance(offer.get("valueAddedTaxIncluded", False), bool))
    _check(not offer.keys() & {"eligibleRegion", "ineligibleRegion", "validFrom", "availabilityStarts", "availabilityEnds", "validForMemberTier",
                               "eligibleCustomerType", "eligibleTransactionVolume", "eligibleDuration",
                               "appliesToDeliveryMethod", "appliesToPaymentMethod"})
    if "priceSpecification" in offer:
        spec = offer["priceSpecification"]
        if isinstance(spec, list):
            _check(len(spec) == 1)
            spec = spec[0]
        _check(isinstance(spec, dict))
        if "valueAddedTaxIncluded" in spec:
            tax = spec["valueAddedTaxIncluded"]
            _check(isinstance(tax, bool) and offer.get("valueAddedTaxIncluded", tax) is tax)
        if "validThrough" in spec:
            _valid_until(spec["validThrough"])
            spec = {k: v for k, v in spec.items() if k != "validThrough"}
        offer = dict(offer, priceSpecification=spec)
    if "pricecurrency" in offer:
        _check("priceCurrency" not in offer and offer["pricecurrency"] == "USD"
               and "price" in offer and "priceSpecification" in offer)
    if "price" not in offer or "priceSpecification" not in offer:
        return storefront_links._unit_price(offer)
    current = offer.copy()
    spec = current.pop("priceSpecification")
    _check(isinstance(spec, dict) and spec.get("@type") in ("PriceSpecification", "UnitPriceSpecification")
           and not spec.keys() - {"@type", "priceType", "price", "priceCurrency", "valueAddedTaxIncluded"}
           and "price" in spec and spec.get("priceCurrency") == "USD")
    kind = spec.get("priceType")
    if "priceType" in spec:
        _check(spec["@type"] == "UnitPriceSpecification" and
               kind in ("https://schema.org/ListPrice", "https://schema.org/StrikethroughPrice"))
    if "pricecurrency" in current:
        _check(kind == "https://schema.org/ListPrice")
        current["priceCurrency"] = current.pop("pricecurrency")
    direct = storefront_links._unit_price(current)
    second = storefront_links._unit_price({"price": spec["price"], "priceCurrency": spec["priceCurrency"]})
    _check(second > direct if kind == "https://schema.org/StrikethroughPrice" else second == direct)
    return direct
