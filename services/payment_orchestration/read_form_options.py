"""Whether a product page still asks the buyer to choose something before the item goes into the cart.

Parsing only, for a link that names no item. A page can describe one item in its data while its cart form offers a
size or a colour: that item is the store's default, and the buyer has not chosen it.
"""
from __future__ import annotations

import re

_CART = re.compile(r"cart|basket|(?:^|[^a-z])bag(?:[^a-z]|$)", re.I)
# Names that common carts give an option control, whatever it holds.
_OPTION = re.compile(r"(?:super_attribute|attribute|group|option)\[|attribute_", re.I)
# An option field that carries this name outside a cart form too, for carts that have no form at all.
_ALONE = re.compile(r"option\[[0-9]+\]")
# How many, where to and how often are asked elsewhere. They do not say which item it is.
_OTHER = re.compile(r"qty|quantity|country|region|currency|zip|postcode|shipping|subscri|frequency|selling_plan"
                    r"|purchase[-_]?(?:type|option)|gift", re.I)


class Controls:
    """Fed with the page's tags in order. `open` is final once the whole page was read."""

    def __init__(self):
        self.form = None  # The open form's key. A form inside it is part of it, as the buyer sees the page.
        self.inner = 0
        self.count = 0
        self.carts = set()
        self.marked = set()  # Forms with a control that is an option by its name or marker.
        self.values = {}  # (form, control) -> its different values, for every other select and radio group
        self.select = None

    def start(self, tag, attrs):
        a = {k: v or "" for k, v in reversed(attrs)}
        self.count += 1
        if tag == "form" and self.form is not None:
            self.inner += 1
        elif tag == "form":
            self.form = a.get("id") or self.count
            named = " ".join(a.get(k, "") for k in ("id", "class", "action", "name"))
            if (_CART.search(named) or "data-cart-item-add" in a) and "data-cart-item-add-from-card" not in a:
                self.carts.add(self.form)
        form, name, kind = a.get("form") or self.form, a.get("name", ""), a.get("type", "").lower()
        if tag == "option" and self.select:
            if a.get("value", "-") and "disabled" not in a:
                self.values[self.select].add(a.get("value", self.count))
            return
        if kind == "hidden":
            return
        if "data-product-attribute" in a or a.get("data-role") == "swatch-options":
            self.marked.add(form)
        if tag not in ("select", "input", "textarea"):
            return
        if _ALONE.fullmatch(name):
            self.carts.add(form)
        if _OPTION.match(name):
            self.marked.add(form)
        elif tag == "select":
            self.select = (form, name or a.get("id") or self.count)
            if not _OTHER.search(str(self.select[1])):
                self.values.setdefault(self.select, set())
            else:
                self.select = None
        elif kind == "radio" and name and not _OTHER.search(name):
            self.values.setdefault((form, name), set()).add(a.get("value", self.count))

    def end(self, tag):
        if tag == "form" and self.inner:
            self.inner -= 1
        elif tag == "form":
            self.form = None
        if tag == "select":
            self.select = None

    @property
    def open(self):
        # An empty select is filled by a script: its choices are unknown, so they are open.
        return bool(self.carts & self.marked) or any(
            form in self.carts and len(values) != 1 for (form, _), values in self.values.items())
