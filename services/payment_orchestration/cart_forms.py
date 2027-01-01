"""Read a single, exact, non-scripted add-to-cart action. Never serialize arbitrary controls."""
from dataclasses import dataclass, field
from fractions import Fraction
from html.parser import HTMLParser
import re
from urllib.parse import urlencode

from services.payment_orchestration.storefront_contract import valid_item_id


def _quantity_limit(value: str) -> Fraction:
    # Only bounded, unsigned decimal literals. Never round a limit across one unit.
    if not value or len(value) > 64 or not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)", value):
        raise ValueError()
    return Fraction(value)


def data_permits_one_unit(attrs: dict, *, stencil=False) -> bool:
    """Merchant data attributes can veto a unit even when the HTML bounds allow it."""
    if attrs.get("data-quantity-min", "1") not in ("0", "1"):
        return False
    for key in ("data-available-stock", "data-quantity-max"):
        # Only Stencil uses zero as an unset maximum. Zero stock always vetoes.
        if key not in attrs:
            continue
        value = attrs[key]
        if stencil and key == "data-quantity-max" and value == "0":
            continue
        if not re.fullmatch(r"[1-9][0-9]{0,9}", value or ""):
            return False
    return True


def require_one_unit(attrs: dict) -> None:
    """Check the merchant's quantity control before building or reusing a cart plan."""
    if attrs.get("value") != "1":
        raise ValueError()
    # A number input steps from its minimum or, when omitted, its literal value.
    base = _quantity_limit(attrs["min"]) if "min" in attrs else 1
    if base > 1 or ("max" in attrs and _quantity_limit(attrs["max"]) < 1):
        raise ValueError()
    step = attrs.get("step", "1")
    if (step or "").lower() != "any":
        increment = _quantity_limit(step)
        if not increment or (1 - base) % increment:
            raise ValueError()


@dataclass(frozen=True)
class Plan:
    method: str
    path: str
    fields: dict[str, str]
    tokens: dict[str, str] = field(repr=False)

    @property
    def binding(self) -> str:
        # CSRF values and cookies rotate. Bind control names and all non-secret values.
        return self.path + "?" + urlencode(sorted(self.fields.items())) + "#" + ",".join(sorted(self.tokens))


class _Forms(HTMLParser):
    def __init__(self, host: str):
        super().__init__()
        self.origin = "https://" + host
        self.inside = False
        self.current = None
        self.plans = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "base" or "form" in a or "formaction" in a or "formmethod" in a:
            raise ValueError()
        if tag == "form":
            if self.inside or len(a) != len(attrs):
                raise ValueError()
            self.inside = True
            action = a.get("action", "").removeprefix(self.origin)
            if action != "/cart" and not re.fullmatch(r"/(?:cart|basket)/(?:add|add-item|add-to-cart)/?", action):
                if re.search("cart|basket|checkout|payment|order", action, re.I):
                    raise ValueError()
                return
            method = a.get("method", "get").upper()
            if (method not in {"GET", "POST"} or "onsubmit" in a or "target" in a
                    or (action == "/cart" and method != "POST")
                    or a.get("enctype", "application/x-www-form-urlencoded") != "application/x-www-form-urlencoded"):
                raise ValueError()
            self.current = Plan(method, action, {}, {})
            self.plans.append(self.current)
        plan = self.current
        if plan is None:
            return
        if not data_permits_one_unit(a):
            raise ValueError()
        # Some Big Cartel quantity controls declare both text and number hints. These produce
        # the same literal "1". Never allow a duplicate name, identifier or value attribute.
        qty_type_hints = (plan.path == "/cart" and tag == "input" and a.get("name") == "cart[add][quantity]"
                          and len(attrs) == len(a) + 1 and [v for k, v in attrs if k == "type"] == ["number", "text"])
        if ((len(a) != len(attrs) and not qty_type_hints)
                or tag in {"select", "textarea", "script", "object", "iframe"}
                or "disabled" in a or any(k.startswith("on") for k in a)):
            raise ValueError()
        if tag not in {"button", "input"}:
            return
        name = a.get("name")
        kind = a.get("type", "submit" if tag == "button" else "text").lower()
        if not name and kind == "submit":
            return
        if not name or name in plan.fields or name in plan.tokens:
            raise ValueError()
        if name in {"quantity", "qty", "cart[add][quantity]"}:
            if tag != "input":
                raise ValueError()
            require_one_unit(a)
        value = a.get("value")
        if plan.path == "/cart":
            if tag == "button" and kind == "submit" and name == "submit" and not value:
                return  # no submit switch or value to forward
            if name == "utf8":
                if kind != "hidden" or value != "✓":
                    raise ValueError()
                plan.fields[name] = value
                return
            if name == "cart[add][id]" and kind != "hidden":
                raise ValueError()
        if not value:
            raise ValueError()
        if name in {"csrf_token", "_token", "form_key", "authenticity_token"}:
            if plan.method != "POST" or kind != "hidden" or not re.fullmatch(r"[A-Za-z0-9+/_.=-]{1,512}", value):
                raise ValueError()
            plan.tokens[name] = value
        elif kind in {"text", "number", "hidden"} or (kind == "submit" and name == "add-to-cart"):
            plan.fields[name] = value
        else:
            raise ValueError()

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False
            self.current = None


class _CartelWitness(_Forms):
    """Static evidence for browser inspection only. Never produce a submittable plan."""

    script = None
    submit = None
    price = None

    def handle_starttag(self, tag, attrs):
        if self.current is not None:
            a = dict(attrs)
            if tag == "script":
                src = a.get("src") or ""
                if (self.script is not None or len(attrs) != 1
                        or not re.fullmatch(r"/assets/instant-checkout-[0-9a-f]{64}[.]js", src)):
                    raise ValueError()
                self.script = src
                return
            if tag == "button":
                if (self.submit is not None or a.get("type") != "submit" or a.get("name", "") not in ("", "submit")
                        or a.get("value") or "formtarget" in a or "formenctype" in a):
                    raise ValueError()
                self.submit = a.get("name", "")
                self.price = a.get("data-selected-price")
            if tag == "input" and a.get("type") == "submit":
                raise ValueError()
        super().handle_starttag(tag, attrs)


def cartel_witness(raw: bytes, host: str, variant: str):
    forms = _CartelWitness(host)
    forms.feed(raw.decode("utf-8"))
    forms.close()
    plan, = forms.plans
    if (forms.inside or forms.submit is None or plan.tokens or plan.path != "/cart" or plan.method != "POST"
            or plan.fields.get("cart[add][id]") != variant or plan.fields.get("cart[add][quantity]", "1") != "1"
            or plan.fields.keys() - {"cart[add][id]", "cart[add][quantity]", "utf8"}):
        raise ValueError()
    return forms.script, forms.submit, "cart[add][quantity]" in plan.fields, forms.price


def parse(raw: bytes, host: str, variant: str) -> Plan:
    forms = _Forms(host)
    forms.feed(raw.decode("utf-8"))
    forms.close()
    plan, = forms.plans
    if plan.path == "/cart":
        # Only Big Cartel's explicit one-item add envelope, never a generic basket update.
        if (forms.inside or not valid_item_id(variant) or plan.fields.get("cart[add][id]") != variant
                or plan.fields.get("cart[add][quantity]", "1") != "1"
                or plan.fields.keys() - {"cart[add][id]", "cart[add][quantity]", "utf8"}):
            raise ValueError()
        return plan
    ids = {"id", "variant_id", "variantId", "product_id", "productId", "sku", "add-to-cart"}
    quantities = {"quantity", "qty"}
    names = plan.fields.keys()
    if (forms.inside or names - ids - quantities or len(names & ids) != 1 or len(names & quantities) > 1
            or not valid_item_id(variant)
            or any(value != (variant if key in ids else "1") for key, value in plan.fields.items())):
        raise ValueError()
    return plan
