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
# Magento's table of a grouped product: each row is an item of its own and has its own quantity.
_ROW = re.compile(r"super_group\[[0-9]+\]")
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
# The same for a list or a group of buttons, as real pages have them beside a product without options.
_ELSE = re.compile(_OTHER.pattern + "|" + _ASIDE.pattern + r"|newsletters?|wishlists?|notify|notifications?|reviews?|rev(?:iew)?ratings?"
                   r"|gdpr|consent|captcha")
_BESIDE = _FILLER | frozenset("block cookie cookies".split())
_PAIR = re.compile(r"price[-_ ]?(?=notif)|customer[-_ ]?(?=currenc)", re.I)
_PAYS = re.compile(r"payment[-_ ]?methods?", re.I)
# The words over a list of the shop's currencies.
_CURRENCY = re.compile(r"\W*(?:display|show|view|see)(?: all)? prices? in\W*", re.I)
# A choice of how the item comes, told by its name together with every one of its values. A gift card is sold by email or by
# post, so those are none of them.
_COMES = re.compile(r"deliver(?:y|ies)|pick[-_ ]?up|fulfil?lment", re.I)
_WAYS = re.compile(r"(?:in[-_ ]?)?store(?:[-_ ]?(?:id|pick[-_ ]?up))?|pick[-_ ]?up(?:[-_ ]?in[-_ ]?store)?|curbside(?:[-_ ]?pick[-_ ]?up)?|bopis"
                   r"|courier|freight|(?:ship|deliver)(?:ping|y)?(?:[-_ ]?to[-_ ]?(?:home|me|store))?|home(?:[-_ ]?delivery)?"
                   r"|(?:standard|ground|express|overnight)(?:[-_ ]?(?:ground|shipping|delivery))*", re.I)
# What a list is likely to ask on a page that has no cart form we know, by any one word of its names. An option can have
# these words too, a country of tea or a state on a map, so this only decides between that page's one item and a refusal.
_SITE = re.compile(r"currenc(?:y|ies)|countr(?:y|ies)|states?|provinces?|zip|post(?:al|code)|lang[a-z]*|locale|sort(?:ing|by)?|orderby"
                   r"|ratings?|stars?|rev(?:iew)?(?:s|ratings?)?|cat|categor(?:y|ies)|department|manufacturers?|search[a-z]*|newsletters?"
                   r"|wishlists?|notify|notifications?|gdpr|consent|captcha|subscri[a-z]*|frequency|birth[a-z]*")
# The same for a name in which every other word says nothing: `rate`, but not `spring_rate`.
_WEAK = re.compile(_SITE.pattern + r"|rate|regions?|ship(?:ping)?|stores?|radius|tax|limit|view|tabs?|tabset|accordion|slides?|slider"
                   r"|carousel|menu|nav")
_MONEY = frozenset("AED AUD BRL CAD CHF CNY CZK DKK EUR GBP HKD HUF IDR ILS INR JPY KRW MXN MYR NOK NZD PHP PLN RON SAR SEK SGD THB "
                   "TRY TWD USD VND ZAR".split())
# A word that says that a control chooses an option, and the ones that take that back.
_NAMES = re.compile(r"sizes?|colou?rs?|flavou?rs?|scents?|shades?|styles?|materials?|finish(?:es)?|fabrics?|grinds?|variants?"
                    r"|variations?|swatch(?:es)?")
_UNNAMES = re.compile(r"\b(?:guide|chart|units?|scheme|theme|mode|finder|calculator|sort|compare|(?:font|text|page) sizes?)\b")
# The prompt of a list without a name says what it does: the order of the reviews, or how many stars they have. Not
# `Order by`, which can ask for one or a dozen.
_SORTS = re.compile(r"\W*sort by\W*", re.I)
_FILTERS = re.compile(r"\W*filter by\W*", re.I)
_STARS = frozenset("012345")
# Cafe24's own modules of the page around the product, such as its list of countries. A product's are called otherwise.
_LAYOUT = re.compile(r"(?<!\S)xans-layout-")
# Whose else it is, in any of its names: a size in the filter of the reviews.
_THEIRS = re.compile(r"\b(?:filters?|facets?|reviews?|ratings?|recommend[a-z]*|related|fbt)\b")
# What a setting has, whatever it is called: `product_variant` in the panel in which a theme is tried out. The words of a
# few languages. Not `1` and `0`, which are sizes too, nor `Y` and `N`, which can be yellow and navy.
_SWITCH = frozenset("yes no true false on off oui non ja nein nee nej si sí não nao sim tak nie".split())
# Less certain, so every other word beside one has to say nothing. The same goes for a text over a list without a name.
_LOOSE = re.compile(_NAMES.pattern + r"|options?|attributes?")
_OVER = _FILLER | frozenset("available choose its pick please preferred the this your".split())
_AROUND = _OVER | frozenset("customer display show shop switcher".split())
# A form that adds the product to the cart, by its name or by one of its fields. The small cart in a page's head has none.
# A review has the product's ID too, so a form that is not called a cart needs its quantity or its button.
_ADDS = re.compile(r"add|variations?_form|product", re.I)
_ADDED = re.compile(r"add|(?:product|item|variant|variation|sku|pid)(?:[-_]?(?:id|code|no|number))?"
                    r"|id[-_]?product", re.I)
_SELLS = re.compile(r"add[-_]?to[-_]?(?:cart|bag|basket).*|(?:cart[-_])?(?:qty|quantity)(?:[-_.].*)?|product_data\[[0-9]+\]\[amount\]", re.I | re.S)
# A form that does something else, by one whole word of its name or the last part of its address.
_SIDE = re.compile(r"account|comments?|contact(?:[-_]us)?|currency|facets|filters?|language|locale|login|newsletter|notify|register|reviews?"
                   r"|search[a-z]*|signin|signup|sort|subscribe|subscription|wishlist")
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


def _ways(name, values):
    known = [v for v in values if v != "null"]  # What a page has for a way that this item does not have.
    return bool(known and _COMES.search(name) and all(_WAYS.fullmatch(str(v).strip()) for v in known))


def _aside(names, values):
    """The same for a list or a group of buttons whose values are known, for a caller that takes a doubt as a choice. Only
    its own name says so, and for a control without one the words over the shop's currencies."""
    own, *labels = names
    if _names_option(labels, values):
        return False
    if said_elsewhere(own) or _named(_PAIR.sub("", own), _ELSE, _BESIDE) or _PAYS.fullmatch(own) or _ways(own, values):
        return True
    return set(_words(own)) <= _FILLER and bool(labels) and all(map(_CURRENCY.fullmatch, labels))


def _names_option(names, values):
    """Whether one of its names can only be an option's, and none of them says whose else it is. A switch chooses no item."""
    if values and _SWITCH.issuperset(str(v).strip().lower() for v in values):
        return False
    # `Size (see size chart)` names one before its note.
    noted = [" ".join(_words(re.sub(r"\([^()]*\)", "", name))) for name in names]
    return not any(map(_THEIRS.search, noted)) and any(
        (_named(name, _LOOSE, _OVER) or any(map(_NAMES.fullmatch, name.split()))) and not _UNNAMES.search(name) and not _ways(name, values)
        for name in noted + [" ".join(_words(name)) for name in names])


def _site(names, values):
    """Whether it may well be one of the shop's own lists, by its names or by its values."""
    return bool(_MONEY.issuperset(map(str, values)) or any(
        any(map(_SITE.fullmatch, _words(n))) or _named(n, _WEAK, _AROUND) or said_elsewhere(n)
        or any(known.fullmatch(n) for known in (_SELLS, _PAYS, _CURRENCY)) or _ways(n, values)
        for n in names))


class Inside:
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
        self.group, self.swatches, self.card = Inside(), Inside(), Inside()
        self.picks = {}  # option, as the platform's own mark names it -> its different values
        self.aside = {}  # The same in another product's card that is still open. It counts if the page ends before the card.
        self.tiles = set()  # The lists of a card that is still open.
        self.stated = set()  # Cafe24's own answer, T or F.
        self.boxes = Inside()  # Ecwid's, one for each option
        self.words = {}  # (form, control) -> its own name and then its labels, for every select and radio group
        self.said = ""  # The last text before a control.
        self.rows = set()  # The quantities of a grouped product's items.
        self.prompts = {}  # (form, control) -> the words of its options without a value, for a list that has no name or label
        self.prompt = None  # The list whose option without a value is open.
        self.adds = set()  # The forms that add an item, whether they are called a cart or not.
        self.sides = set()  # Forms that say that they are for something else.
        self.buyers = set()  # Forms that ask who the buyer is.
        self.owned = set()  # Lists of values that the platform marks, so `picks` counts them, and those of other products' cards.

    def start(self, tag, attrs):
        a = {k: v or "" for k, v in reversed(attrs)}
        self.count += 1
        self.prompt = None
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
            else:
                last = a.get("action", "").split("?")[0].rstrip("/").rsplit("/", 1)[-1].split(".")[0].lower()
                words = [last, *_words(" ".join(a.get(k, "") for k in ("id", "class", "name", "role")))]
                if "data-cart-item-add-from-card" in a or any(map(_SIDE.fullmatch, words)):
                    self.sides.add(self.form)
        form, name, kind = a.get("form") or self.form, a.get("name", ""), a.get("type", "").lower()
        if tag in ("input", "select") and _ROW.fullmatch(name):
            self.rows.add(name)
        if tag in ("input", "select", "button"):
            if form is not None and form not in self.sides and (_SELLS.fullmatch(name) or (form in self.carts and _ADDED.fullmatch(name))):
                self.adds.add(form)
            if form is not None and (kind in ("email", "password") or _BUYER.search(name)):
                self.buyers.add(form)
        if tag == "option" and self.select:
            # A value that cannot be picked today is still one of the choices. A prompt is not.
            value = a.get("value", "" if "disabled" in a else "-")
            if not value and self.words.get(self.select) == [""]:
                self.prompt = self.select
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
            if kind == "checkbox" or self.looped:
                self.marked.add(self.boxes.mark)  # An extra, without which the item can be bought, or a control for any number of values.
            if kind != "checkbox":
                self.values.setdefault(key, set()).update([a.get("value", self.count)] if kind == "radio" else [])
            return
        option, alone = _OPTION.match(name), _ALONE.fullmatch(name)
        choice = tag == "select" or kind in ("radio", "checkbox")
        if alone and choice:
            self.carts.add(form)
        at = form
        if self.card.open and form not in self.carts:
            form = ("card", form)  # The product may have a list with the same name.
        if tag == "select":
            said, self.said = self.said, ""  # The words over one list are not the next one's.
            # SAP names its language and its currency list `code`. The ID tells them apart.
            key = (form, (a.get("id") if name == "code" else name) or a.get("id") or self.count)
            self.select = key if (option or not _other(key[1])) and not _LAYOUT.search(a.get("class", "")) else None
            if self.select:
                self.values.setdefault(key, set())
                # What the page calls it: its own name, then its labels. Without a label it is the short text before it.
                own = key[1] if isinstance(key[1], str) else ""
                labels = [a[k] for k in ("aria-label", "title", "aria-labelledby") if a.get(k)]
                if not own and not labels and (_CURRENCY.fullmatch(said) or _named(said, _LOOSE, _OVER) or (
                        not re.search("[0-9]", said) and _named(said, _WEAK, _AROUND))):
                    labels = [said]  # `One size fits most` and `12 reviews` say nothing about the list after them.
                if name and a.get("id") and name != "code":
                    labels.append(a["id"])
                self.words[key] = [own, *labels]
                if form != at:
                    self.tiles.add(key)
        elif kind == "radio" and (name or self.looped) and (option or not _other(name)):
            self.values.setdefault((form, name), set()).add(a.get("value", self.count))
            self.words[form, name] = [name]
            if form != at:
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
            self.said = " ".join(text.split())
            if self.prompt:
                self.prompts[self.prompt] = (self.prompts.get(self.prompt, "") + " " + self.said)[:80]

    def end(self, tag):
        self.prompt = None
        if not self.template:
            self.group.end(tag)
            self.swatches.end(tag)
            carded = bool(self.card.open)
            self.card.end(tag)
            self.boxes.end(tag)
            if carded and not self.card.open:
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
        if len(self.rows) > 1:
            return "rows"
        if ("T" in self.stated or carts & self.marked
                or any(len(values) > 1 for picks in (self.picks, self.aside) for values in picks.values())):
            return "mark"
        if any(form in carts and len(values) != 1 for (form, _), values in self.values.items()):
            return "form"
        return "list" if any(self._outside(*at, values) for at, values in self.values.items()) else None

    def _of_reviews(self, at, values):
        """Whether a list without a name says in its prompt that it sorts, or that it filters and has nothing but stars."""
        prompt = self.prompts.get(at, "")
        return bool(_SORTS.fullmatch(prompt) or (_FILTERS.fullmatch(prompt) and _STARS.issuperset(values)))

    def _outside(self, form, name, values):
        """Whether a list or a group of buttons outside every cart form asks for the item. One inside was counted already."""
        at, names = (form, name), self.words.get((form, name), [""])
        form = form[1] if isinstance(form, tuple) else form  # In a card that the page never closes.
        if form in self.sides or at in self.owned or "F" in self.stated or len(values) == 1 or self._of_reviews(at, values):
            return False
        if _names_option(names, values):
            # When the product has a form of its own, a size in another form is a filter or a question about its fit.
            return form is None or form in self.adds or not self.adds
        # Without the name of an option: only in the product's own form, or on a page that has none.
        return bool(values) and form not in self.buyers and (form in self.adds or not self.adds) and not _site(names, values)

    @property
    def unnamed(self):
        """Whether the page asks for an option that no item ID names: the one in its data is the whole product's."""
        return "box" if any(str(form).startswith(_BOXED) and len(values) != 1 for (form, _), values in self.values.items()) else None

    @property
    def several(self):
        """The same for a caller that would rather answer nothing than the store's default: any control with several
        values, wherever it stands and whoever it belongs to."""
        # Cafe24's list is in `open` already, unless the page says that it is another product's.
        return self.open or ("marked" if self.marked - {_CAFE} else None) or (
            "any" if any(len(values) != 1 and at[0] != _CAFE and not _aside(self.words.get(at, [""]), values) and not self._of_reviews(at, values)
                         for at, values in self.values.items()) else None)

    def asks(self, wanted):
        """Whether the buyer still has to choose, given the item that the caller named. The log says where we saw it."""
        seen = self.open if wanted is None else self.unnamed
        if seen:
            logger.warning("agent_purchases: open_choice seen=%s", seen)
        return bool(seen)
