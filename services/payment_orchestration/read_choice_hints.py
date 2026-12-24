"""Anything on a page that may be a choice of item, for a caller that would rather answer nothing than the default.

`read_form_options` counts only what is certainly a choice: a wrong count there refuses a product that was readable. Here
a wrong hint costs one extra read, and a missed one shows the buyer the store's default as if it were the only item. So
a button is a hint unless its own words say what else it does. This is still no proof: a store can draw a choice without
any of these signs.
"""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlsplit

from services.payment_orchestration import read_script_hints
from services.payment_orchestration.read_form_options import ADDRESS, ITEM, Inside, said_elsewhere

_OPTION = r"(?:size|colou?r|flavou?r|scent|shade|variant|variation|option|attribute)s?"
# Names that themes give the control of an option, and one of its values: `size-selector__list`, `size-btn`, `colorOption`.
_CONTROL = re.compile(_OPTION + r"[-_]{0,2}(?:select|selector|selection|picker|chooser|switcher|swatch)(?:e?s)?(?![a-z])", re.I)
# A list of facts about the product has `attribute-values` too.
_VALUE = re.compile(r"(?!attributes?[-_]{0,2}values?(?![a-z]))" + _OPTION + r"[-_]{0,2}(?:btn|button|option|item|value|box|tile|chip|pill|choice|link|radio)s?(?![a-z])", re.I)
# A field that carts name for a chosen option: `bundle_option[3][1]`, `productOptions[]`, and Magento's `links[]` for the
# files that are sold one by one.
_FIELD = re.compile(r"(?:option|attribute|variant|variation)[a-z_-]{0,20}\[|\Alinks\[", re.I)
# A quantity for each of several items: `qty[7]`, `QTY.A-1`, `cartEntries[0].quantity`.
_ROWS = re.compile(r"(?:qty|quantity)[.\[].+|cartEntries\[[0-9]+\]\.quantity", re.I | re.S)
# Several items that are sold as a set, as Cafe24 and Salesforce name them.
_SET = re.compile(r"(?<!\S)(?:xans-product-setproduct|set-items?|product-set-(?:detail|item)s?)(?!\S)")
_DATA = re.compile(r"data-(?:size|colou?r|flavou?r|scent|shade|variant|variation|option|sku)(?:-?(?:id|value|name|sku))?")
# The words over a choice.
_ASKS = re.compile(r"\b(?:sizes?|colou?rs?|flavou?rs?|scents?|shades?|styles?|materials?|finish|packs?|lengths?|widths?|variants?"
                   r"|variations?|options?)\b|^\W*(?:select|choose|pick(?![ -]?up))\b", re.I)
# The same in any text. A suggested product's button says `Choose options` too, so an option needs its article.
_CHOOSE = re.compile(r"\b(?:select|choose|pick)\s+(?:(?:a|an|any|your|the|one|of|from|product|item|available|preferred|desired)\s+)*"
                     r"(?:sizes?|colou?rs?|flavou?rs?|scents?|shades?|styles?|materials?|lengths?|widths?|variants?|variations?"
                     r"|(?<=an\s)options?|(?<=your\s)options?)\b", re.I)
# An element of the shop's own that is named after an option: `<size-picker>`.
_ELEMENT = re.compile(r"(?:^|-)(?:size(?!-(?:guide|chart))|colou?r(?!-(?:scheme|mode|theme))|flavou?r|scent|shade|swatch|variant|variation|option|sku)(?:e?s)?(?:-|$)")
_NAMED = re.compile(r"variant|variation|option|sku|size|colou?r|type", re.I)
_SIZES = frozenset("xxs xs s m l xl xxl xxxl 2xl 3xl 4xl small medium large x-small x-large xx-large".split())
_NAMES = ("class", "id", "name", "data-role", "data-testid", "data-hook")
# SAP's place for the cart button and for the options, on every product's page: it says nothing about this one.
_SLOT = re.compile(r"(?<![^\s])page-details-variants-select(?:-component)?(?![^\s])")
_PRESSED = {"aria-pressed", "aria-checked"}
# One of these in a button's text says that it does something else. A word that can also be a value is left out: clear,
# cookies, filter, gallery, load, plus, print, slide, support, zip.
_ELSEWHERE = frozenset("""
    accept account add alert allow answer apply ask browse buy calculate call cancel cart chart chat checkout close
    collapse compare confirm consent contact continue copy coupon create decline decrease delete delivery
    description details dismiss download edit email enlarge estimate expand favorite favorites favourite favourites feedback
    find follow forgot fullscreen go guide help increase info information join learn less login logout
    manage map menu message minus more navigation necessary newsletter next notify ok open password pause pay paypal play
    policy postcode preferences prev previous privacy qty quantity question questions quote read register reject remove reply
    report request reset return returns review reviews save scroll search see send settings share shipping show sign skip
    specifications submenu submit subscribe terms thumbnail toggle translate update upload video view wishlist write zoom
""".split())
_PHRASE = re.compile(r"back to |(?:pre-?)?order(?: now)?$|quick |0(?:\.00)?$|[0-9][0-9.,]* (?:items?|reviews?|ratings?|stars?)\b|[0-9]+ of [0-9]"
                     r"|(?:slide|page|image|photo|picture|thumbnail|dot) [0-9]|(?:size|materials?) (?:&|and) "
                     r"|button\.[a-z]+$", re.I)  # The last is the key of a text that is missing.
# A part of the page that a button names as its own.
_PLACE = re.compile(r"currenc|languag|locale|countr|slick-(?:dot|arrow|prev|next)|swiper-(?:pagination|button)|navbar|hamburger"
                    r"|(?<![a-z])(?:footer|main|mega)[-_]nav(?![a-z])|(?<![a-z])quantity[-_]?(?:up|down)(?![a-z])"
                    r"|carousel-(?:indicator|control|dot)|paginat|accordion|(?<!p)review|rating|cookie|consent|affirm|decline"
                    r"|wishlist|search|newsletter|social|(?:menu|nav)[-_]?(?:toggle|button|btn|icon|trigger)"
                    r"|(?<![a-z])login[-_]drawer(?![a-z])|(?<![a-z])(?:set|select)[-_]store(?![a-z])", re.I)
# A button that opens the login has a `data-option` for what comes after it.
_LOGIN = re.compile(r"(?<![a-z])login[-_]drawer(?![a-z])", re.I)
# A part of the shop's menu: `rugs-by-style`.
_BROWSE = re.compile(r"[a-z]+-by-[a-z]+", re.I)
# Salesforce's place for suggested products, and the card of each one.
_TILE = re.compile(r"(?<!\S)product-tile(?!\S)")
_SUGGESTED = re.compile(r"(?<!\S)(?:product-)?recommendations(?:-(?:container|slider|carousel))?(?!\S)")
# A line of the shop's menu, which a script opens. It holds the link to the page that it is for.
_MENU = re.compile(r"(?<!\S)nav(?!\S)")
# The words over the pictures of the product, which are tabs.
_PICTURES = re.compile(r"\W*(?:select|choose|pick) (?:an? |the )?(?:gallery|image|photo|picture|thumbnail)(?: (?:item|image|photo|picture))?"
                       r" to (?:display|view|enlarge|zoom)\W*", re.I)
# Cafe24 has this sentence on every product's page, hidden where there is no option. Its lists of options say so themselves.
_ADDED_BELOW = re.compile(r"\badded below when you select an option\b\.?", re.I)
# The shop's support pages have a number of their own for the same product.
_SUPPORT = re.compile(r"/support/", re.I)
# What a link to the product's own address asks for instead.
_QUERY = re.compile(r"utm_.*|.*(?:review|sort|order|page|currency|lang|locale|country|share|print|email|wish|compare|coupon|login"
                    r"|return|redirect|token|session|clid|cart).*|ref|sid|tab|action|route", re.I | re.S)


class Hints:
    """Fed with the page's tags and text."""

    def __init__(self, path):
        self.path = path
        self.count = 0
        self.suggested = Inside()
        self.kept = None  # What the page showed before the suggested products that are open.
        self.cards = Inside()
        self.leads = self.main = False  # Whether one of their cards has a link to another page, and whether this product is among them.
        self._fresh()
        self.button = None  # The open one: its tag, how many of the same are open in it, its words, its attributes, whether it is a line of a menu.
        self.heading = None  # The open legend or label's words.
        self.said = ""  # The end of the text so far.

    def _fresh(self):
        self.stated = set()  # Our words for the signs that are enough alone.
        self.values, self.sizes, self.labels = set(), set(), set()
        self.named = {}  # an attribute or an address's field -> its different values
        self.data = []  # The page's scripts, and its attributes that hold data.

    def _suggest(self, tag, a):
        """Suggested products have options of their own. What stands among them is set aside until they end."""
        mark = tag in ("div", "section", "aside") and _SUGGESTED.search(a.get("class", ""))
        if mark and not self.suggested.open:
            self._pressed()
            self.kept = self.stated, self.values, self.sizes, self.labels, self.named, self.data
            self._fresh()
            self.cards = Inside()
            self.leads = self.main = False
        self.suggested.start(tag, bool(mark))
        if self.kept:
            self.cards.start(tag, tag in ("div", "section", "li", "article") and bool(_TILE.search(a.get("class", ""))))
        self.main |= tag == "h1"

    def _suggested(self):
        """They ended. All of it counts if this can be the page's own product after all: under the page's heading, with its
        own address, or without the card of another one. Only a list or a group of radio buttons counts anywhere (`Controls`)."""
        self._pressed()
        stated, values, sizes, labels, named, data = self.kept
        if self.main or not self.leads:
            stated |= self.stated
            values |= self.values
            sizes |= self.sizes
            labels |= self.labels
            for key, seen in self.named.items():
                named.setdefault(key, set()).update(seen)
            data += self.data
        else:
            self.said = ""  # Their last words are not the start of what comes next.
        self.stated, self.values, self.sizes, self.labels, self.named, self.data = self.kept
        self.kept = None

    def start(self, attrs, tag):
        a = {k: v or "" for k, v in reversed(attrs)}
        self.count += 1
        self._suggest(tag, a)
        names = _SLOT.sub("", " ".join(a[k] for k in _NAMES if k in a))
        if "swatch" in names.lower() or any("swatch" in k for k in a):
            self.stated.add("swatch")
        if _CONTROL.search(names) or (tag in ("input", "select") and _FIELD.search(a.get("name", ""))):
            self.stated.add("control")
        if "-" in tag and _ELEMENT.search(tag) and not said_elsewhere(tag):
            self.stated.add("element")
        if _VALUE.search(names):
            self.values.add(self.count)
        if _SET.search(a.get("class", "")):
            self.stated.add("set")
        if tag == "input" and _ROWS.fullmatch(a.get("name", "")):
            self.named.setdefault("rows", set()).add(a["name"])
        # Salesforce and VTEX name the value, so the same button for a phone and for a desk counts once.
        if "data-attr-value" in a:
            self.values.add(a["data-attr-value"])
        button = {m[1] for m in ITEM.finditer(a.get("class", ""))}
        if button:
            self.values.update(button - {None, "selected"} or {self.count})
        for key, value in a.items():
            if "dwvar_" in value:
                for option, chosen in ADDRESS.findall(value):
                    if chosen:
                        self.named.setdefault(option, set()).add(chosen)
            if "[" in value or value.lstrip()[:1] == "{":
                self.data.append(f'\n"{key}":{value}')
            elif value and _NAMED.search(key):
                self.data.append(f'\n"{key}":"{value[:80]}"')
            if (value and _DATA.fullmatch(key) and not (tag == "a" and _SUPPORT.match(a.get("href", "")))
                    and not (key == "data-option" and _LOGIN.search(names))):
                self.named.setdefault(key, set()).add(value)
        if tag == "a" and a.get("href"):
            self._link(a["href"])
        self._roles(tag, a)
        self._button(tag, a)

    def _link(self, href):
        try:
            to = urlsplit(href.strip())
        except ValueError:
            return
        # The product's own address with something chosen in it. A link with a host and no path leads to that site's first page.
        if (to.path or ("" if to.netloc else self.path)).rstrip("/") != self.path.rstrip("/"):
            self.leads |= bool(self.cards.open) and to.scheme in ("", "http", "https")
        elif to.path or to.query:
            self.main = True
            if any(not _QUERY.fullmatch(k) for k, _ in parse_qsl(to.query[:4000], keep_blank_values=True)):
                self.stated.add("link")

    def _roles(self, tag, a):
        # A search box suggests with the same roles. A country or language picker says that it is one.
        if (a.get("role", "").lower() in ("radio", "radiogroup", "option", "listbox")
                or a.get("aria-haspopup", "").lower() == "listbox") and tag != "input":
            if not any(said_elsewhere(a[k]) for k in ("aria-label", "name", "id") if a.get(k)):
                self.stated.add("role")

    @staticmethod
    def _nowhere(tag, a):
        """Whether it is a link for a script. One without an address needs a click of its own."""
        href = a.get("href", "" if "onclick" in a else "/")[:100].strip().lower()
        return tag == "a" and (href in ("", "#") or href.startswith("javascript:"))

    def _button(self, tag, a):
        words = a.get("aria-label") or a.get("value") or a.get("alt") or a.get("title", "")
        if tag == "input":
            if a.get("type", "").lower() in ("button", "submit", "image"):
                self._label(words, a)
        elif a.get("role", "").lower() != "tab" and (
                tag == "button" or a.get("role", "").lower() == "button" or _PRESSED & a.keys()
                or ("onclick" in a and tag in ("li", "div", "span", "td", "img")) or self._nowhere(tag, a)):
            if self.button and tag == "a":
                a = {**a, "role": "button"}  # It may hold the only words of a clicked line.
            self._pressed()  # A button in a button is one of its own, and so is the next one after one that was never closed.
            self.button = [tag, 0, [words], a, tag == "li" and _MENU.search(a.get("class", ""))]
            if tag == "img":
                self._pressed()
        elif self.button:
            self.button[1] += tag == self.button[0]
            self.button[2].append(a.get("alt", "") if tag == "img" else "")
            if tag == "a" and self.button[4] and a.get("href", "").strip()[:1] not in ("", "#"):
                self.button = None
        if tag in ("legend", "label"):
            self.heading = [a.get("aria-label", "")]
        elif tag in ("fieldset", "div", "ul") and a.get("aria-label"):
            role = a.get("role", "").lower()
            if not (role == "tablist" and _PICTURES.fullmatch(a["aria-label"])) and not (role == "menu" and _BROWSE.fullmatch(a["aria-label"])):
                self._asked(a["aria-label"])

    def _pressed(self):
        if self.button:
            self._label(" ".join(self.button[2]), self.button[3])
            self.button = None

    def _label(self, words, a):
        words, pressed = " ".join(words.split()), bool(_PRESSED & a.keys())
        told = re.findall(r"[^\W_]+", words.lower())
        # `3 Pack Save 10%` and `Buy 2` are values. `Go to slide 2` is none: its first word says so.
        number = any(c.isdigit() for c in words)
        does = _ELSEWHERE.intersection(told[:1] if number else told) - ({"buy"} if number else set())
        if ((len(words) > 40 and not pressed) or does or _PHRASE.match(words.lstrip("$( ")) or said_elsewhere(words)
                or (not number and a.get("href", "").strip() == "#" and not ({"role", "onclick"} | _PRESSED) & a.keys())
                or _PLACE.search(" ".join(a[k] for k in _NAMES if k in a))):
            return
        if "aria-expanded" in a:
            self._asked(words)  # It opens something: a part of the text, or the list of an option.
        elif told or pressed:
            self.labels.add(" ".join(told) or self.count)  # One without words can be a colored dot.

    def _asked(self, words):
        if len(words) <= 60 and _ASKS.search(words) and not said_elsewhere(words):
            self.stated.add("heading")

    def script(self, text):
        self.data.append(text)

    def text(self, text):
        if text.lstrip()[:1] in ("[", "{"):
            self.data.append("\n" + text)
        said = _ADDED_BELOW.sub("", " ".join((self.said + " " + text).split()))
        if _CHOOSE.search(said):
            self.stated.add("text")
        self.said = said[-60:]
        if len(text) < 40 and text.strip().lower() in _SIZES:
            self.sizes.add(text.strip().lower())
        for words in (self.button[2] if self.button else None, self.heading):
            if words is not None and len(words) < 50:
                words.append(text[:80])

    def end(self, tag):
        if self.button and tag == self.button[0]:
            if self.button[1]:
                self.button[1] -= 1
            else:
                self._pressed()
        if self.heading is not None and tag in ("legend", "label"):
            self._asked(" ".join(" ".join(self.heading).split()))
            self.heading = None
        if self.kept:
            self.cards.end(tag)
            self.suggested.end(tag)
            if tag == "template":  # They may have begun in it.
                self.main, self.suggested = True, Inside()
            if not self.suggested.open:
                self._suggested()

    @property
    def listed(self):
        """Whether the page's data lists more than one. Only asked for a page that shows no choice."""
        return read_script_hints.choice("".join((self.kept[-1] if self.kept else []) + self.data))

    @property
    def found(self):
        """Every sign of a choice, in words of ours for the log. Empty without one."""
        if self.kept:
            self.main = True  # Suggested products that never end.
            self._suggested()
        counted = {"values": self.values, "sizes": self.sizes, "buttons": self.labels, "named": max(self.named.values(), key=len, default=())}
        return "+".join(sorted(self.stated | {k for k, seen in counted.items() if len(seen) > 1}))
