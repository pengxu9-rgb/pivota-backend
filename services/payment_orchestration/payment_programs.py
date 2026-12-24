"""Which partner programs take which way of paying: the ONE table, and the order they are asked in.

THE RULE. The buyer says how they want to pay, we choose the rail, and the card they actually use decides what happens
next. No other module may tie a card brand to a rail. A partner that takes another brand, or a new partner, is a row here.

TWO FACTS, NEVER ONE. What was STATED (`payment_method` on the create, sent by the agent and stored as such on the
purchase's own row) narrows the choice of rail. What was PAID WITH is the card the partner's own record names. The first
is never the buyer's proof: that stays the card they add and the approval they give on the page.

SETTINGS TAKE AWAY OR REORDER, NEVER ADD. `PAYMENT_PROGRAMS_OFF` names rows to switch off and `PAYMENT_METHOD_ORDER` the
order for a method; a name that is no row, or a row that does not take the method, is ignored. Both act only on a
purchase that states a method: a create that states none is routed exactly as before this module. Every rail's own dials
still apply after it.

DARK BY DEFAULT: `PAYMENT_METHOD_CHOICE_ENABLED`. Off, a create that states a method is refused (`NOT_AVAILABLE`, nothing else
to state) and opens nothing: it is never opened as if nothing had been said. It is in the request's fingerprint either way
(routes/agent_commerce_reap._request_hash), so a retry of a purchase opened while it was on replays.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple

from config.platform import is_sandbox
from services.payment_orchestration import a2a_rail

logger = logging.getLogger(__name__)

ENABLED_ENV = "PAYMENT_METHOD_CHOICE_ENABLED"
OFF_ENV = "PAYMENT_PROGRAMS_OFF"
ORDER_ENV = "PAYMENT_METHOD_ORDER"

#: The create's refusal when nothing that is on takes the stated method (400: the caller may state another).
NOT_AVAILABLE = "payment_method_not_available"

VISA, MASTERCARD, SHOP_PAY = "card:visa", "card:mastercard", "wallet:shop_pay"
#: Every card network a caller may state or a partner may name, by its letters and digits. A label not here says nothing.
_NETWORKS: Mapping[str, str] = {
    "visa": "visa", "mastercard": "mastercard", "mc": "mastercard", "amex": "amex", "americanexpress": "amex",
    "discover": "discover", "jcb": "jcb", "diners": "diners", "dinersclub": "diners",
    "dinersclubinternational": "diners", "unionpay": "unionpay", "cup": "unionpay", "chinaunionpay": "unionpay",
    "unionpayinternational": "unionpay", "maestro": "maestro",
}
_WALLETS = frozenset({"shop_pay"})

LIVE, SANDBOX = "live", "sandbox"


def _always() -> bool:
    return True


def _agentpay_on() -> bool:
    return a2a_rail.mc_enabled() and a2a_rail.checkout_step_enabled()  # without the checkout step no such card pays


def _shop_pay_on() -> bool:
    from services.payment_orchestration import router  # it imports this module

    return router.shop_pay_create_dials_on()


@dataclass(frozen=True)
class Program:
    name: str
    rail: str
    accepts: FrozenSet[str]
    #: Where it may run at all. A row reaches LIVE only on a named automated test or a real order.
    where: FrozenSet[str]
    #: A dial of the program's own, beyond its rail's (the router applies those).
    dial: Callable[[], bool] = _always
    #: The currencies it pays in, when it is held to fewer than its rail is. None: the rail's own.
    currencies: Optional[FrozenSet[str]] = None


#: In the order asked when no setting says otherwise. LIVE, that is today's: the A2A rail, then Reap.
PROGRAMS: Tuple[Program, ...] = (
    Program("a2a_visa", "a2a", frozenset({VISA}), frozenset({LIVE})),
    Program("a2a_agentpay", "a2a", frozenset({MASTERCARD}), frozenset({LIVE}), _agentpay_on,
            a2a_rail.MC_TOKEN_CURRENCIES),
    # Whether Reap's page takes a Mastercard is not known, so it is not claimed.
    Program("reap_visa", "reap", frozenset({VISA}), frozenset({LIVE, SANDBOX})),
    Program("shop_pay", "shop_pay", frozenset({SHOP_PAY}), frozenset({LIVE}), _shop_pay_on),
)
#: The sandbox's own order: Visa stays on the rail that is simulated there.
_DEFAULT_ORDER: Mapping[str, Mapping[str, Tuple[str, ...]]] = {SANDBOX: {VISA: ("reap_visa", "a2a_visa")}}


def enabled() -> bool:
    return (os.getenv(ENABLED_ENV) or "").strip().lower() in {"1", "true", "yes", "on"}


def stated_method(value: Any) -> Optional[str]:
    """`{"type": "card", "network": "visa"}` or `{"type": "wallet", "wallet": "shop_pay"}` as `card:visa` /
    `wallet:shop_pay`; None when absent. ValueError on anything else: no field is guessed, no extra one ignored."""
    if value is None:
        return None
    if isinstance(value, dict) and set(value) == {"type", "network"} and value["type"] == "card":
        if value["network"] in _NETWORKS.values():
            return f"card:{value['network']}"
    if isinstance(value, dict) and set(value) == {"type", "wallet"} and value["type"] == "wallet":
        if isinstance(value["wallet"], str) and value["wallet"] in _WALLETS:
            return f"wallet:{value['wallet']}"
    raise ValueError("payment_method is not one this door reads")


def as_stated(method: str) -> Dict[str, str]:
    """`stated_method`'s input again, for an answer that names what can be stated instead."""
    kind, _, name = method.partition(":")
    return {"type": kind, "network" if kind == "card" else "wallet": name}


def method_of_card(label: Any) -> Optional[str]:
    """The method a partner's own card label is, or None for a label that names no network we know."""
    if not isinstance(label, str):
        return None
    network = _NETWORKS.get(re.sub(r"[^a-z0-9]", "", label.lower()))
    return f"card:{network}" if network else None


def _names(raw: Optional[str], separator: str) -> List[str]:
    return [part.strip() for part in (raw or "").split(separator) if part.strip()]


def _order(method: str, where: str) -> Tuple[str, ...]:
    """The names to ask first for a method: the setting's (`card:visa=reap_visa>a2a_visa; ...`), else the default's."""
    for entry in _names(os.getenv(ORDER_ENV), ";"):
        key, sep, names = entry.partition("=")
        if sep and key.strip() == method:
            return tuple(_names(names, ">"))
    return _DEFAULT_ORDER.get(where, {}).get(method, ())


def programs_for(method: str, currency: Optional[str] = None) -> Tuple[Program, ...]:
    """The programs that are on here and take `method`, in the order to ask them. `currency` is the purchase's: a program
    that does not pay in it is not asked (no currency given: not checked). A row the order leaves out comes after
    the ones it names: a setting reorders, it does not switch off."""
    where = SANDBOX if is_sandbox() else LIVE
    off = set(_names(os.getenv(OFF_ENV), ","))
    on = [p for p in PROGRAMS if method in p.accepts and where in p.where and p.name not in off and p.dial()
          and (not currency or p.currencies is None or str(currency).upper() in p.currencies)]
    order = _order(method, where)
    return tuple(sorted(on, key=lambda p: order.index(p.name) if p.name in order else len(order)))


def rails_for(method: str, currency: Optional[str] = None) -> Tuple[str, ...]:
    """The rails to ask for `method`, first choice first, each once."""
    return tuple(dict.fromkeys(p.rail for p in programs_for(method, currency)))


def available(*, rail: Optional[str] = None, but: Optional[str] = None,
              currency: Optional[str] = None) -> List[Dict[str, str]]:
    """What a caller could state instead (`but` the one it stated), on one rail or on any."""
    methods = sorted({m for p in PROGRAMS for m in p.accepts} - {but})
    return [as_stated(m) for m in methods if (rail in rails_for(m, currency) if rail else rails_for(m, currency))]


def other_network(stated: Any, card_label: Any) -> bool:
    """A SAVED card that is known to be another kind than the one stated: never picked FOR the buyer, who is asked for the
    card they named instead. Whether the rail takes it plays no part: that is for a card the buyer adds or chooses."""
    paid = method_of_card(card_label) if stated else None
    return paid is not None and paid != stated


def wrong_card(rail: str, stated: Any, card_label: Any, currency: Optional[str] = None) -> bool:
    """The buyer's card is not the method stated and `rail` has nothing on that takes it: the purchase must stop before
    approval, on this rail (never moved to another). False for a purchase that stated nothing, for the stated method
    itself, for another card the SAME rail takes, and for a label that names no network we know (no evidence: the rail's
    own checks decide, as before).

    `ENABLED_ENV` is not asked: only a create made while it was on stores a method, and what that buyer said still holds
    after it goes off, and in a worker process nobody switched on. The programs' own settings (`OFF_ENV`, a program's
    dial) are read here, so the web and both workers must be given the same ones."""
    if not stated:
        return False
    paid = method_of_card(card_label)
    return paid is not None and paid != stated and rail not in rails_for(paid, currency)
