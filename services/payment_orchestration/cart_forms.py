"""Read a single, exact, non-scripted add-to-cart action. Never serialize arbitrary controls."""
from dataclasses import dataclass, field
from html.parser import HTMLParser
import re
from urllib.parse import urlencode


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
            if not re.fullmatch(r"/(?:cart|basket)/(?:add|add-item|add-to-cart)/?", action):
                if re.search("cart|basket|checkout|payment|order", action, re.I):
                    raise ValueError()
                return
            method = a.get("method", "get").upper()
            if (method not in {"GET", "POST"} or "onsubmit" in a or "target" in a
                    or a.get("enctype", "application/x-www-form-urlencoded") != "application/x-www-form-urlencoded"):
                raise ValueError()
            self.current = Plan(method, action, {}, {})
            self.plans.append(self.current)
        plan = self.current
        if plan is None:
            return
        if (len(a) != len(attrs) or tag in {"select", "textarea", "script", "object", "iframe"}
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
        value = a.get("value")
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


def parse(raw: bytes, host: str, variant: str) -> Plan:
    forms = _Forms(host)
    forms.feed(raw.decode("utf-8"))
    forms.close()
    plan, = forms.plans
    ids = {"id", "variant_id", "product_id", "sku", "add-to-cart"}
    quantities = {"quantity", "qty"}
    names = plan.fields.keys()
    if (forms.inside or names - ids - quantities or len(names & ids) != 1 or len(names & quantities) > 1
            or not re.fullmatch(r"[1-9][0-9]{0,19}", variant)
            or any(value != (variant if key in ids else "1") for key, value in plan.fields.items())):
        raise ValueError()
    return plan
