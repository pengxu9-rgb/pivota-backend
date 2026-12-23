"""Whether a product page still asks the buyer to choose something before the item goes into the cart.

Parsing only, for a link that names no item. A page can describe one item in its data while its cart form offers a
size or a colour: that item is the store's default, and the buyer has not chosen it. Some platforms offer the choice
with buttons or lists outside every form and mark them as their own: those marks count too. A store that offers its
options in a way not known here is not caught, so this never proves that a product has no options.
"""
from __future__ import annotations

from html.parser import HTMLParser
import re

_CART = re.compile(r"cart|basket|(?:^|[^a-z])bag(?:[^a-z]|$)", re.I)
# Names that common carts give an option control.
_OPTION = re.compile(r"(?:super_attribute|attribute|group|option)\[|(?:product_)?attribute_"
                     r"|product_data\[[0-9]+\]\[product_options\]|(?:select|radio|checkbox)___", re.I)
# Of these, the ones that name an option outside a cart form too, for carts whose form does not say it is one.
_ALONE = re.compile(r"option\[[0-9]+\]|product_attribute_[0-9_]+|product_data\[[0-9]+\]\[product_options\]\[[0-9]+\]"
                    r"|(?:SELECT|RADIO|CHECKBOX)___[A-Za-z0-9_.-]+___[0-9]+")
# A platform's own mark of an option control, wherever it stands: Cafe24's product number and Squarespace's option name.
_OWN = ("option_product_no", "data-variant-option-name")
# VTEX's buttons: one group for each option, one item for each of its values, named in the class.
_GROUP = re.compile(r"skuSelectorSubcontainer--([^ ]+)")
_ITEM = re.compile(r"skuSelectorItem(?:--([^ ]+))?(?= |$)")
# Salesforce's list of one option, each value an address of the same product.
_CHOICE = re.compile(r"[?&](dwvar_[^=&]+)=([^&]+)")
# Cafe24's own statement in a page script.
_SCRIPT = re.compile(r"""\bhas_option\s*=\s*(["'])T\1""")
# How many, where to and how often are asked elsewhere. They do not say which item it is. `quantity-<anything>`,
# `cart[7][qty]` and a cart line's `updates[7]` ask how many. Otherwise every word of a control's name has to be one of
# these: `pack_quantity`, `Quantity / Size`, `gift_size` or `Region / Plug type` is a choice of item.
_COUNT = re.compile(r"(?:qty|quantity)(?:[-_\[].*)?|.*\[(?:qty|quantity)\](?:\[\])?"
                    r"|(?:items|updates)\[(?:[a-z:_-]*[0-9][a-z0-9:_-]*)?\]", re.I | re.S)
_OTHER = re.compile(r"(?:item|product|cart|order|line)?(?:qty|quantity|quantities)|countr(?:y|ies)|regions?"
                    r"|currenc(?:y|ies)|zip(?:code)?|postcode|shipping|subscri[a-z]*|frequency|selling(?:plan)?"
                    r"|purchase(?:type|options?)?|gift(?:wrap(?:ping)?|message)?")
_FILLER = frozenset("address box cart code delivery estimate field form group input interval item items js line list main "
                    "message method number option options order picker plan product section select selector state template "
                    "type value wrap wrapping".split())
# What a prompt that is shown first and cannot be picked has as its value. Any other value there is a sold-out choice.
_PROMPT = re.compile(r"[0-]*|-1|[^a-z0-9]*(?:default|none|null|undefined|please|choose|select|pick)(?:[^a-z].*)?", re.I | re.S)


def _other(name):
    if _COUNT.fullmatch(str(name)):
        return True
    words = [w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+", str(name)) if len(w) > 2 or w == "js"]
    named = [w for w in words if _OTHER.fullmatch(w)]
    return bool(named) and all(w in _FILLER for w in words if w not in named)


class Controls:
    """Fed with the page's tags in order. `open` is final once the whole page was read."""

    def __init__(self):
        self.form = None  # The open form's key. A form inside it is part of it, as the buyer sees the page.
        self.inner = 0
        self.template = 0  # The depth inside a <template> outside every cart form: markup kept for other uses.
        # One entry for each <template> open in a cart form, false for a shadow root. A script may repeat what is in it.
        self.built = []
        self.looped = 0  # How many of them are true.
        self.count = 0
        self.carts = set()
        self.marked = set()  # Forms with an option control whose values are not in the page.
        self.values = {}  # (form, control) -> its different values, for every select and radio group
        self.select = None
        self.group = None  # The option that the platform's own mark named last, and the different values of each one.
        self.picks = {}

    def start(self, tag, attrs):
        a = {k: v or "" for k, v in reversed(attrs)}
        self.count += 1
        # Inside the cart form, a script builds the options from it. A shadow root is on the page as it stands.
        repeated = tag == "template" and not {"shadowrootmode", "shadowroot"} & a.keys()
        if self.template or (repeated and self.form not in self.carts):
            self.template += tag == "template"
            return
        if tag == "template" and self.form in self.carts:
            self.built.append(repeated)
            self.looped += repeated
        self._pick(tag, a)
        if tag == "form" and self.form is not None:
            self.inner += 1
        elif tag == "form":
            self.form = a.get("id") or self.count
            named = " ".join(a.get(k, "") for k in ("id", "class", "action", "name"))
            if (_CART.search(named) or "data-cart-item-add" in a) and "data-cart-item-add-from-card" not in a:
                self.carts.add(self.form)
        form, name, kind = a.get("form") or self.form, a.get("name", ""), a.get("type", "").lower()
        if tag == "option" and self.select:
            # A value that cannot be picked today is still one of the choices. A prompt is not.
            value = a.get("value", "" if "disabled" in a else "-")
            if value and not ({"disabled", "selected"} <= a.keys() and _PROMPT.fullmatch(value)):
                self.values[self.select].add(a.get("value", self.count))
                if self.looped:
                    self.marked.add(self.select[0])
            return
        if kind == "hidden":
            return
        if "data-product-attribute" in a or a.get("data-role") == "swatch-options":
            self.marked.add(form)
        own = next((k for k in _OWN if k in a), None)
        if own and tag in ("select", "ul", "ol"):
            form = "own " + own
            self.carts.add(form)
            if tag != "select":
                self.marked.add(form)
        if tag not in ("select", "input", "textarea"):
            return
        option, alone = _OPTION.match(name), _ALONE.fullmatch(name)
        choice = tag == "select" or kind in ("radio", "checkbox")
        if alone and choice:
            self.carts.add(form)
        if tag == "select":
            key = (form, name or a.get("id") or self.count)
            self.select = key if own or option or not _other(key[1]) else None
            if self.select:
                self.values.setdefault(key, set())
        elif kind == "radio" and (name or self.looped) and (option or not _other(name)):
            self.values.setdefault((form, name), set()).add(a.get("value", self.count))
            if self.looped:
                self.marked.add(form)
        elif option and (choice or not alone):
            # Text typed into an option field (an engraving) picks none of the store's options.
            self.marked.add(form)

    def _pick(self, tag, a):
        """Salesforce's values, each under its option, and VTEX's buttons."""
        if "data-attr" in a:
            self.group = "attr " + a["data-attr"]
        if a.get("data-attr-value"):
            self.picks.setdefault(self.group, set()).add(a["data-attr-value"])
        elif tag == "option" and self.select:
            for option, value in _CHOICE.findall(a.get("value", "")):
                self.picks.setdefault((self.select, option), set()).add(value)
        classes = a.get("class", "")
        if "skuSelector" in classes:
            group = _GROUP.search(classes)
            if group:
                self.group = "sku " + group[1]
            item = {m[1] for m in _ITEM.finditer(classes)}
            if item:
                # The chosen button has one more class than the others, `selected`. One without a name counts by itself.
                named = item - {None, "selected"}
                self.picks.setdefault(self.group, set()).update(named or {self.count})

    def script(self, text):
        if _SCRIPT.search(text):
            self.picks["script"] = {True, False}

    def end(self, tag):
        if self.template:
            self.template -= tag == "template"
            return
        if tag == "template" and self.built:
            self.looped -= self.built.pop()
        if tag == "form" and self.inner:
            self.inner -= 1
        elif tag == "form":
            self.form = None
        if tag == "select":
            self.select = None

    @property
    def open(self):
        # An empty select is filled by a script: its choices are unknown, so they are open.
        return (bool(self.carts & self.marked) or any(len(values) > 1 for values in self.picks.values())
                or any(form in self.carts and len(values) != 1 for (form, _), values in self.values.items()))


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.options, self.inline = Controls(), False

    def handle_starttag(self, tag, attrs):
        self.inline = tag == "script"
        self.options.start(tag, attrs)

    def handle_endtag(self, tag):
        self.inline = False
        self.options.end(tag)

    def handle_data(self, text):
        if self.inline:
            self.options.script(text)


def asks(raw: bytes) -> bool:
    """Whether this page asks the buyer to choose, for a caller that does not parse it for anything else."""
    page = _Page()
    page.feed(raw.decode("utf-8"))
    page.close()
    return page.options.open
