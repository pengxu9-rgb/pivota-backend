"""Currency-aware minor-unit conversion.

One shared implementation so the charge path (PSP amounts) and the display path
(session totals) can never round differently. Zero-decimal currencies follow
Stripe's documented list (https://stripe.com/docs/currencies#zero-decimal): for
those, the minor unit IS the major unit (JPY 300 charges as amount=300, not
30000 — a 100x overcharge if converted naively).
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from types import MappingProxyType
from typing import Any, Mapping, Union

# Stripe's documented zero-decimal currencies.
ZERO_DECIMAL_CURRENCIES = frozenset(
    {
        "BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA",
        "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF",
    }
)


# The currencies whose minor-unit exponent EVERY converter in this repo agrees on AND that matches
# ISO 4217: this module (x1 / x100), agent_card_issuance.to_minor_units (the card cap) and the
# Shopify preflight's amount_to_minor, routes.psp_routes._minor_unit_factor, reap_agentic_purchase's
# _exponent and the reap ledger's amount_minor_or_none (tests/test_woo_checkout_link_preflight.py checks
# each). Three-digit currencies (KWD, BHD ...) are absent on purpose: the converters DISAGREE on them
# (x100 here and in card issuance, x1000 in the PSP routes, exponent 3 in crawled_price), as on ISK
# (ISO 0; x100 here, x1 in card issuance); and any code not listed is absent. A comparison of a
# merchant's minor units with ours is only sound for a currency in this table; refuse the rest.
AGREED_MINOR_EXPONENTS: Mapping[str, int] = MappingProxyType({
    "USD": 2, "CAD": 2, "AUD": 2, "NZD": 2, "SGD": 2, "HKD": 2, "EUR": 2, "GBP": 2,
    "JPY": 0, "KRW": 0,
})  # fmt: skip


def agreed_minor_exponent(currency: Any) -> Union[int, None]:
    """The exponent from AGREED_MINOR_EXPONENTS for an exact upper-case ISO code, else None."""
    return AGREED_MINOR_EXPONENTS.get(currency) if isinstance(currency, str) else None


def to_minor_units(amount: Any, currency: Any) -> int:
    """Convert a major-unit amount to PSP minor units for `currency`.

    Decimal/ROUND_HALF_UP throughout — never binary-float multiplication. A
    None/invalid amount resolves to 0 (callers guard for missing totals before
    charging).
    """
    try:
        value = Decimal(str(amount if amount is not None else "0"))
    except Exception:
        return 0
    code = str(currency or "").strip().upper()
    factor = 1 if code in ZERO_DECIMAL_CURRENCIES else 100
    try:
        return int((value * factor).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return 0


def from_minor_units(amount_minor: Any, currency: Any) -> Union[int, float]:
    """Inverse of `to_minor_units`: PSP minor units back to major units.

    The exact mirror matters wherever a minor-unit charge amount is written into
    a MAJOR-unit column (e.g. the `payments.amount` record): a naive
    `amount_cents / 100.0` records a JPY 300 charge as 3.0 — a 100x understated
    payment row for every zero-decimal currency.

    Zero-decimal currencies return an int (the minor unit IS the major unit);
    everything else returns a float with exactly 2 decimals via Decimal
    arithmetic (never binary-float division).
    """
    try:
        value = Decimal(str(amount_minor if amount_minor is not None else "0"))
    except Exception:
        return 0
    code = str(currency or "").strip().upper()
    if code in ZERO_DECIMAL_CURRENCIES:
        try:
            return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        except Exception:
            return 0
    try:
        return float((value / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    except Exception:
        return 0.0
