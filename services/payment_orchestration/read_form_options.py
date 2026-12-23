"""Whether a product page still asks the buyer to choose something before the item goes into the cart.

Parsing only, for a link that names no item. A page can describe one item in its data while its cart form offers a
size or a colour: that item is the store's default, and the buyer has not chosen it. Some platforms offer the choice
with buttons or lists outside every form and mark them as their own: those marks count too. A page whose product has a
cart form keeps its options in it. On a page without one, any list with several values may be an option, unless it says
that it asks something else. A store that offers its options in a way not known here is not caught, so this never proves
that a product has no options.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)
_CART = re.compile(r"cart|basket|(?:^|[^a-z])bag(?:[^a-z]|$)", re.I)
# Names that common carts give an option control.
_OPTION = re.compile(r"(?:super_attribute|attribute|group|option)\[|(?:product_)?attribute_"
                     r"|product_data\[[0-9]+\]\[product_options\]|(?:select|radio|checkbox)___", re.I)
# Of these, the ones that name an option outside a cart form too, for carts whose form does not say it is one.
_ALONE = re.compile(r"option\[[0-9]+\]|product_attribute_[0-9_]+|product_data\[[0-9]+\]\[product_options\]\[[0-9]+\]"
                    r"|(?:SELECT|RADIO|CHECKBOX)___[A-Za-z0-9_.-]+___[0-9]+")
# A platform's own mark of an option control, wherever it stands: Cafe24's product number and Squarespace's option name.
# On a select its values count. On a list the mark does.
_OWN = ("option_product_no", "data-variant-option-name")
_CAFE = "own option_product_no"
# Ecwid draws each option of the product in a box with this class, outside every form. Its data has the ID of the product
# alone, whatever the buyer picks.
_BOX = "details-product-option"
_BOXED = "own " + _BOX
# VTEX's buttons: one group for each option, one item for each of its values, named in the class.
_GROUP = re.compile(r"skuSelectorSubcontainer--([^ ]+)")
ITEM = re.compile(r"skuSelectorItem(?:--([^ ]+))?(?= |$)")
# Salesforce's list of one option, each value an address of the same product.
ADDRESS = re.compile(r"[?&](dwvar_[^=&?]+)=([^&]*)")
# Cafe24's own statement in a page script.
_SCRIPT = re.compile(r"""\bhas_option\s*=\s*["']([TF])["']""")
# Another product's card, as Salesforce and VTEX name it. What it offers is not this product's choice.
_CARD = re.compile(r"(?:^|\s)product-tile(?=\s|$)|(?:^|\s)vtex-product-summary-")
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


# What a control outside the product asks instead. Not `language` or `year`: a book or a car part is sold by them.
_ASIDE = re.compile(r"sort(?:ing|by)?|orderby|ratings?|stars|lang|locale|categor(?:y|ies)|department|manufacturers?|search")
# The same for a list or a group of buttons alone. Not `delivery`: a gift card is sold by email or by post.
_ELSE = re.compile(_OTHER.pattern + "|" + _ASIDE.pattern + r"|newsletters?|wishlists?|notify|notifications?|reviews?|rev(?:iew)?ratings?"
                   r"|gdpr|consent|captcha|payments?")
# Words beside these that ask nothing themselves.
_BESIDE = _FILLER | frozenset("block cookie cookies customer price site".split())
# The words over a list of the shop's currencies.
_CURRENCY = re.compile(r"\W*(?:display|show|view|see)(?: all)? prices? in\W*", re.I)
# A choice of how the item comes, told by its name together with every one of its values.
_COMES = re.compile(r"deliver(?:y|ies)|pick[-_ ]?up|fulfil?lment", re.I)
_WAYS = re.compile(r"(?:^|[^a-z])(?:store|pick|ship|ground|standard|express|home|deliver|curbside|bopis|courier|freight|overnight)", re.I)
# The shop's own languages, told the same way: `en`, `de-DE`, or the address of the page in that language.
_TONGUE = re.compile(r"[a-z]{2}(?:[-_][a-z]{2})?|(?:https?:/)?/.*", re.I | re.S)
# A word that says what a control chooses, and the ones beside it that take that back.
_NAMES = re.compile(r"sizes?|colou?rs?|flavou?rs?|scents?|shades?|styles?|materials?|finish(?:es)?|fabrics?|grinds?|variants?"
                    r"|variations?|swatch(?:es)?")
_UNNAMES = re.compile(r"filters?|facets?|guide|chart|units?|scheme|theme|mode|finder|calculator|reviews?|ratings?|recommend[a-z]*"
                      r"|sort|compare|font|page")
# Less certain, so every other word beside one has to say nothing. The same goes for a text over a list without a name.
_LOOSE = re.compile(_NAMES.pattern + r"|options?|attributes?")
_OVER = _FILLER | frozenset("available choose its pick please preferred the this your".split())
# A form that adds the product to the cart, by its name or by one of its fields. The small cart in a page's head has none.
_ADDS = re.compile(r"add|variations?_form|product", re.I)
_ADDED = re.compile(r"add(?:[-_]?to[-_]?(?:cart|bag|basket))?|(?:product|item|variant|variation|sku|pid)(?:[-_]?(?:id|code|no|number))?"
                    r"|id[-_]?product|(?:cart[-_])?(?:qty|quantity)(?:[-_.].*)?", re.I | re.S)
# A form that does something else, by one whole word of its name, the last part of its address, or a question about the buyer.
_SIDE = frozenset("account comment comments contact currency facets filter filters language locale login newsletter notify register"
                  " review reviews search signin signup sort subscribe subscription wishlist".split())
_BUYER = re.compile(r"e-?mail|password", re.I)


def _words(name):
    return [w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+", str(name))]


def _named(name, known, filler=_FILLER):
    """Whether one word of a control's name is known, and every other one says nothing."""
    words = [w for w in _words(name) if len(w) > 2 or w == "js"]
    named = [w for w in words if known.fullmatch(w)]
    return bool(named) and all(w in filler for w in words if w not in named)


def _other(name):
    """Whether a control in a cart form asks how many, where to or how often."""
    return bool(_COUNT.fullmatch(str(name))) or _named(name, _OTHER)


def said_elsewhere(name):
    """Whether a control's own name says that it does not choose the item."""
    return _other(name) or _named(name, _ASIDE)


def _aside(name, values):
    """The same for a list or a group of buttons, of which the values are known."""
    return bool(said_elsewhere(name) or _named(name, _ELSE, _BESIDE) or _CURRENCY.fullmatch(name)
                or (values and _COMES.search(name) and all(_WAYS.search(str(v)) for v in values)))


def _names_option(names, values):
    """Whether one of its names can only be an option's."""
    return any((_named(name, _LOOSE, _OVER) or (any(map(_NAMES.fullmatch, _words(name)))
                                                and not any(map(_UNNAMES.fullmatch, _words(name))))) and not _aside(name, values)
               for name in names)


def _asks_else(names, values):
    """Whether a control asks something else than which item it is. Its own name decides, and only a control without one
    is judged by its label. An option's name counts for more than the rest, wherever it stands."""
    return any(_aside(name, values) for name in (names[:1] if names and names[0] else names)) and not _names_option(names, values)


class _Inside:
    """The marked elements that are open, the innermost one last."""

    def __init__(self):
        self.open = []

    def start(self, tag, mark):
        if mark:
            self.open.append([mark, tag, 0])
        elif self.open and self.open[-1][1] == tag:
            self.open[-1][2] += 1

    def end(self, tag):
        if self.open and self.open[-1][1] == tag:
            if self.open[-1][2]:
                self.open[-1][2] -= 1
            else:
                self.open.pop()

    @property
    def mark(self):
        return self.open[-1][0] if self.open else None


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
        self.group, self.swatches, self.card = _Inside(), _Inside(), _Inside()
        self.picks = {}  # option, as the platform's own mark names it -> its different values
        self.aside = {}  # The same in another product's card that is still open. It counts if the page ends before the card.
        self.stated = set()  # Cafe24's own answer, T or F.
        self.boxes = _Inside()  # Ecwid's, one for each option
        self.words = {}  # (form, control) -> what the page calls it, for every select and radio group
        self.said = ""  # The last text before a control.
        self.adds = set()  # The cart forms that add an item. The others hold what is in the cart already.
        self.sides = set()  # Forms that say that they are for something else.
        self.owned = set()  # Lists of values that the platform marks, so `picks` counts them, and those of other products' cards.
        self.tiles = set()  # The lists of a card that is still open, as `aside`.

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
        self.boxes.start(tag, "%s %d" % (_BOXED, self.count) if _BOX in a.get("class", "").split() else None)
        if tag == "form" and self.form is not None:
            self.inner += 1
        elif tag == "form":
            self.form = a.get("id") or self.count
            named = " ".join(a.get(k, "") for k in ("id", "class", "action", "name"))
            if (_CART.search(named) or "data-cart-item-add" in a) and "data-cart-item-add-from-card" not in a:
                self.carts.add(self.form)
                if _ADDS.search(named) or "data-cart-item-add" in a:
                    self.adds.add(self.form)
            elif "data-cart-item-add-from-card" in a or not _SIDE.isdisjoint(_words(" ".join(a.get(k, "") for k in ("id", "class", "name")))
                                      + [a.get("action", "").split("?")[0].rstrip("/").rsplit("/", 1)[-1].split(".")[0].lower()]):
                self.sides.add(self.form)
        form, name, kind = a.get("form") or self.form, a.get("name", ""), a.get("type", "").lower()
        if tag in ("input", "select", "button"):
            if form in self.carts and _ADDED.fullmatch(name):
                self.adds.add(form)
            if form is not None and (kind in ("email", "password") or _BUYER.search(name)):
                self.sides.add(form)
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
        if self.boxes.mark and (tag == "select" or kind in ("radio", "checkbox")):
            # The shop system says that it is an option, whatever its name is.
            key = (self.boxes.mark, "")
            self.carts.add(self.boxes.mark)
            if tag == "select":
                self.select = key
            if kind == "checkbox":
                self.marked.add(self.boxes.mark)  # An extra. The item can be bought without it.
            else:
                self.values.setdefault(key, set()).update([a.get("value", self.count)] if kind == "radio" else [])
            return
        option, alone = _OPTION.match(name), _ALONE.fullmatch(name)
        choice = tag == "select" or kind in ("radio", "checkbox")
        if alone and choice:
            self.carts.add(form)
        if tag == "select":
            # SAP names its language and its currency list `code`. The ID tells them apart.
            key = (form, (a.get("id") if name == "code" else name) or a.get("id") or self.count)
            self.select = key if option or not _other(key[1]) else None
            if self.select:
                self.values.setdefault(key, set())
                # Without any name, a text before it that says nothing else is its label.
                labels = [a.get(k, "") for k in ("id", "aria-label", "title")]
                if not name and not any(labels) and (_CURRENCY.fullmatch(self.said) or _named(self.said, _LOOSE, _OVER)):
                    labels = [self.said]
                self.words[key] = ["" if name == "code" else name, *labels]
                if self.card.open:
                    self.tiles.add(key)
        elif kind == "radio" and (name or self.looped) and (option or not _other(name)):
            self.values.setdefault((form, name), set()).add(a.get("value", self.count))
            self.words[form, name] = [name]
            if self.card.open:
                self.tiles.add((form, name))
            if self.looped:
                self.marked.add(form)
        elif option and (choice or not alone):
            # Text typed into an option field (an engraving) picks none of the store's options.
            self.marked.add(form)

    def _pick(self, tag, a):
        """Salesforce's values, each under its option, and VTEX's buttons."""
        classes = a.get("class", "")
        if tag != "img":  # A card's own picture has its name too, and no end.
            self.card.start(tag, bool(_CARD.search(classes)))
        group = _GROUP.search(classes) if "skuSelector" in classes else None
        self.swatches.start(tag, "swatches %d" % self.count if tag == "ul" else None)
        self.group.start(tag, "attr " + a["data-attr"] if "data-attr" in a else "sku " + group[1] if group else None)
        picks = self.aside if self.card.mark else self.picks
        if a.get("data-attr-value"):
            picks.setdefault(self.group.mark, set()).add(a["data-attr-value"])
            self.owned.add(self.select)
        elif tag == "option" and self.select:
            for option, value in ADDRESS.findall(a.get("value", "")):
                self.owned.add(self.select)
                if value:
                    picks.setdefault((self.select, option), set()).add(value)
        elif "swatchanchor" in classes and self.swatches.mark:
            # The address holds the other chosen options too, so the links of one list are counted.
            picks.setdefault(self.swatches.mark, set()).add(self.count)
        if "skuSelector" in classes:
            item = {m[1] for m in ITEM.finditer(classes)}
            if item:
                # The chosen button has one more class than the others, `selected`. One without a name counts by itself.
                named = item - {None, "selected"}
                picks.setdefault(self.group.mark, set()).update(named or {self.count})

    def script(self, text):
        self.stated.update(_SCRIPT.findall(text))

    def text(self, text):
        if text.strip():
            self.said = " ".join(text.split())[-60:]

    def end(self, tag):
        if not self.template:
            self.group.end(tag)
            self.swatches.end(tag)
            self.card.end(tag)
            self.boxes.end(tag)
            if not self.card.open:
                self.aside.clear()
                self.owned |= self.tiles
                self.tiles.clear()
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
        """Where the page asks the buyer to choose, in a word of ours for the log. None if we saw nothing that does."""
        # An empty list is filled by a script: its choices are unknown, so they are open.
        carts = self.carts - {_CAFE} if "F" in self.stated else self.carts  # That list is another product's.
        if self.unnamed:
            return "box"
        if ("T" in self.stated or carts & self.marked
                or any(len(values) > 1 for picks in (self.picks, self.aside) for values in picks.values())):
            return "mark"
        if any(form in carts and len(values) != 1 for (form, _), values in self.values.items()):
            return "form"
        return "list" if any(self._outside(*at, values) for at, values in self.values.items()) else None

    def _outside(self, form, name, values):
        """Whether a list or a group of buttons outside every cart form asks for the item."""
        names = self.words.get((form, name), ())
        if (form in self.carts or form in self.sides or (form, name) in self.owned or "F" in self.stated or len(values) == 1
                or _asks_else(names, values)):
            return False
        if self.adds or not values:
            # The product has a form for its options. In another form it is a filter or a review.
            return _names_option(names, values) and (form is None or not self.adds)
        return not ("lang" in str(name).lower() and all(_TONGUE.fullmatch(str(v)) for v in values))

    @property
    def unnamed(self):
        """Whether the page asks for an option that no item ID names: the one in its data is the whole product's."""
        return "box" if any(str(form).startswith(_BOXED) and len(values) != 1 for (form, _), values in self.values.items()) else None

    @property
    def several(self):
        """The same for a caller that would rather answer nothing than the store's default: any control with several
        values, wherever it stands and whoever it belongs to."""
        carts = {_CAFE} if "F" in self.stated else set()
        return self.open or ("marked" if self.marked - carts else None) or (
            "any" if any(len(values) != 1 and at[0] not in carts and not _asks_else(self.words.get(at, ()), values)
                         for at, values in self.values.items()) else None)

    def asks(self, wanted):
        """Whether the buyer still has to choose, given the item that the caller named. The log says where we saw it."""
        seen = self.open if wanted is None else self.unnamed
        if seen:
            logger.warning("agent_purchases: open_choice seen=%s", seen)
        return bool(seen)
