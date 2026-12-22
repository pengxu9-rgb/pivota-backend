"""Advisory promotion signals from a public product page. No eligibility, cart or price decisions.

Only recognize complete, short offers. Never return merchant text, coupon strings or URLs.
Amounts use the caller's verified market currency, and are dropped when the page states another one. A quantity is the advertised paid count,
not permission to change the basket. A bundle selling price is never a saving.
"""
from __future__ import annotations

from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import re

from services.market_registry import market_or_none
from services.payment_orchestration import page_currency, promotion_blocks as blocks
from utils.money import agreed_minor_exponent


_SYMBOLS = {
    "$": "USD", "us$": "USD", "ca$": "CAD", "c$": "CAD", "hk$": "HKD",
    "a$": "AUD", "au$": "AUD", "nz$": "NZD", "s$": "SGD", "sg$": "SGD",
    "€": "EUR", "£": "GBP", "₩": "KRW", "jp¥": "JPY",
}
_MONEY = re.compile(r"(?<![\w.,-])((?:(?:us|ca?|hk|au?|nz|sg?) ?)?\$|jp¥|[€£₩]|usd|cad|aud|nzd|sgd|hkd|eur|gbp|krw|jpy) *"
                    r"([0-9]{1,10}(?:\.[0-9]{1,2})?)(?![\w.]|,[0-9])")
_SPEND = re.compile(r"(?<!\w)(?:(?:on|with|for) (?:all )?(?:orders? |purchases? )?|(?:when you )?spend |orders? )?"
                    r"(?:(over|above|at least|from|of|starting at) )?(@[01])(\+| or more| and up| and over)?"
                    r"(?: (?:purchase|orders?))?(?!\w)")
_RESTRICTIONS = {
    "code": r"(?:(?:enter|use|with|using) )?(?:promo |coupon |discount )?code[: ]+[\w-]{2,32}",
    "first_order": r"(?:(?:on|for) )?(?:your )?(?:first (?:order|purchase)|new customers?)(?: only)?",
    "member": r"(?:for )?(?:vip |loyalty )?members?(?:[ -]only)?",
    "payment": r"(?:with|using) (?:your )?(?:visa|mastercard|amex|paypal|apple pay)(?: card)?(?: only)?",
    "subscription": r"(?:on |for )?(?:subscriptions?|subscribers?)(?: only)?|subscribe and(?= save)",
    "exclusions": (r"exclusions apply|terms apply|(?:on |of )?(?:select(?:ed)?|eligible|qualifying|full[- ]price) "
                   r"(?:items|products|orders|styles)|ground(?= shipping)"),
    "limited_time": r"(?:for a )?limited time(?: only)?|(?:today|this weekend|this week) only|ends (?:today|tonight)",
    "up_to": r"up to",
}
_REGION = re.compile(r"\b(?:(?:in|to|for|within) (?:the )?)?(?:(?:contiguous|continental) )?"
                     r"(usa?|united states|canada|hong kong|japan|australia|new zealand|singapore|uk)"
                     r"(?: orders)?(?: only)?\b")
_COUNTRIES = {"us": "US", "usa": "US", "united states": "US", "canada": "CA", "hong kong": "HK",
              "japan": "JP", "australia": "AU", "new zealand": "NZ", "singapore": "SG", "uk": "GB"}
_REJECT = re.compile(r"\b(?:no|not|never|without|expired|ended|unavailable|ineligible|except|excluded|"
                     r"excluding|excludes|cannot|out of stock|sold out|unless|disabled|was)\b|n't|[@?<>]")


def _minor(value, exponent):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ValueError
    whole, _, fraction = str(value).partition(".")
    if (not re.fullmatch("[0-9]{1,10}", whole) or len(fraction) > exponent or str(value).endswith(".")
            or (fraction and not re.fullmatch("[0-9]+", fraction))):
        raise ValueError
    n = int(whole + fraction.ljust(exponent, "0"))
    if not 0 < n <= 10**9:
        raise ValueError
    return n


def _quantity(value):
    n = int({"one": "1", "two": "2", "three": "3"}.get(value, value))
    if not 0 < n <= 10000:
        raise ValueError
    return n


def _offer(copy, currency, market, exponent):
    """Reduce a short line to a closed vocabulary. Reject left-over clauses and mixed currencies."""
    line = " ".join(copy.lower().split()).strip(" !:|").rstrip(".")
    if (not line or len(line) > 220 or _REJECT.search(line)
            or re.search(r"\bcode (?:required|necessary|needed|only|applies)\b", line)):
        return
    # Strip only a complete call to action, never arbitrary text after a benefit.
    line = re.sub(r"(?:[. !]+)(?:see details|details|shop now|learn more(?: ≫)?|shop men shop women)$", "", line)
    line = line.removeprefix("🚚 ").removeprefix("eligible for ")
    # An order-by reminder separated by a pipe is not a date on the offer.
    line = re.sub(r"^(?:holiday )?order cutoff [a-z]{3,9} \d{1,2}(?:st|nd|rd|th)? \| (?=free shipping )",
                  "", line)
    line = re.sub(r"\bu\.s\.(?= |$)|\bu\.s\b", "us", line)
    line = line.replace("domestic (usa)", "usa").replace("48 contiguous states.", "contiguous us")
    line = line.replace(" — ", " ").replace(". terms apply", " terms apply")
    line = line.replace(" on this product when you order ", " on orders ")
    line = re.sub(r"^(?:holiday )?sale (?=up to )", "limited time ", line)
    line = re.sub(r"^(?:ship ?)(?=free standard shipping )", "", line)
    line = re.sub(r"(?<=orders) (over [^ ]+) & free returns$", r" \1", line)
    if line.endswith(" at checkout") and "code" in line:
        line = line.removesuffix(" at checkout")
    if re.fullmatch(r"(?:please see the drop down arrow next to the quantity box for )?bulk price savings\. "
                    r"this will also get you reduced shipping rates", line):
        return {"kind": "shipping_discount", "restrictions": ["exclusions"]}
    amounts = {}

    def money(match):
        unit, number = match.groups()
        unit = unit.replace(" ", "")
        if len(amounts) >= 2 or _SYMBOLS.get(unit, unit.upper()) != currency:
            raise ValueError
        token = f"@{len(amounts)}"
        amounts[token] = _minor(number, exponent)
        return token

    line = _MONEY.sub(money, line).replace("subscribe & save", "subscribe and save")
    if re.search(r"[$€£¥₩]", line):
        return
    if shipping := re.fullmatch(r"free (standard )?shipping w/ (@0) order", line):
        line = f"free {shipping[1] or ''}shipping on orders of @0"
    if re.fullmatch(r"shipping cost @0 spend @1 and over for free standard shipping", line):
        line = "free standard shipping on @1 and over"
    if re.fullmatch(r"save (\d{1,2}%) on your first subscription order, then \1 on every recurring order\."
                    r"(?: enjoy free shipping and cancel anytime)?", line):
        # The first and recurring discount must agree. Subscription shipping is a
        # separate service and cannot be merged with the storefront's shipping.
        line = "subscribe and save " + line.split()[1]
    restrictions = []
    for region in _REGION.finditer(line):
        if _COUNTRIES[region[1]] != market:
            return
        restrictions = ["region"]
    line = _REGION.sub(" ", line)
    for name, pattern in _RESTRICTIONS.items():
        line, count = re.subn(r"\b(?:" + pattern + r")\b", " ", line)
        if count:
            restrictions.append(name)
    line = re.sub(r"[ ,!&:|]+", " ", line).strip()
    if "code" in restrictions:
        line = line.removeprefix("for ")
    result = {}
    if re.fullmatch(r"(?:(?:get|enjoy) )?(?:free|complimentary) (?:standard )?(?:shipping|delivery)(?: on all orders)?"
                    r"|(?:standard )?(?:shipping|delivery) (?:is )?free", line):
        result["kind"] = "free_shipping"
    elif not line and "code" in restrictions:
        result["kind"] = "coupon"
    elif line in ("coupon", "clip coupon", "apply coupon"):
        result["kind"] = "coupon"
    elif line in ("pricing", "price", "prices", "discount", "exclusive") and "member" in restrictions:
        result["kind"] = "member"
    elif bundle := re.fullmatch(r"(?:buy )?([0-9]{1,5}) for @[01](?: bundle)?", line):
        if len(amounts) != 1 or _quantity(bundle[1]) < 2:
            return
        result.update(kind="bundle", minimum_quantity=_quantity(bundle[1]))
    elif pack := re.fullmatch(r"([0-9]{1,5}) for ([0-9]{1,5})", line):
        if _quantity(pack[1]) != _quantity(pack[2]) + 1:
            return
        result.update(kind="bogo", minimum_quantity=_quantity(pack[2]))
    else:
        # A money token followed by "off", or following "save", is the benefit, not the spend.
        spend = [m for m in _SPEND.finditer(line)
                 if not line[m.end():].startswith((" off", " back", " cashback", " cash back", " store credit"))
                 and not line[:m.start()].endswith("save ")]
        if spend:
            if len(spend) != 1:
                return
            m = spend[0]
            if m[1] in ("over", "above"):
                if m[3]:
                    return
                boundary = "exclusive"
            elif m[3] or m[1] in ("at least", "from", "starting at") or "spend " in m[0]:
                boundary = "inclusive"
            else:
                boundary = "unknown"
            result.update(threshold_minor=amounts[m[2]], boundary=boundary)
            line = (line[:m.start()] + " " + line[m.end():]).strip()
        line = re.sub(r"^(?:and )?(?:get|enjoy|receive) ", "", line)
        if re.fullmatch(r"(?:free|complimentary) (?:standard )?(?:shipping|delivery)|ship free", line):
            result["kind"] = "free_shipping"
        elif re.fullmatch(r"(?:a )?free (?:gift|sample)(?: with (?:any )?purchase)?|gift with purchase", line):
            result["kind"] = "gift"
            restrictions.append("noncash")
        elif line in ("bogo", "bogo free"):
            result["kind"] = "bogo"
        elif match := re.fullmatch(r"buy ([0-9]{1,5}|one|two|three) (?:and )?get (?:1|one) free", line):
            result.update(kind="bogo", minimum_quantity=_quantity(match[1]))
        else:
            quantity = re.search(r"\b(?:when you )?buy ([0-9]{1,5}|one|two|three)\+?(?: items?)?(?= |$)", line)
            if quantity:
                result["minimum_quantity"] = _quantity(quantity[1])
                line = (line[:quantity.start()] + line[quantity.end():]).strip()
                line = re.sub(r"^get (?:1|one) ", "bogo ", line)
            benefit = re.fullmatch(
                r"(?:(bundle|bogo) )?(?:(?:and )?(?:get|save|take|earn) )?"
                r"([0-9]{1,3}(?:\.[0-9]{1,2})? ?%|@[01])(?: (off|cash ?back|back|store credit))?"
                r"( on shipping| shipping| on delivery| sitewide| your order)?", line)
            if not benefit or (not benefit[3] and "save " not in line):
                return
            if benefit[2].endswith("%"):
                bps = _minor(benefit[2][:-1].strip(), 2)
                if bps > 10000:
                    return
                result.update(kind="percent_off", percent_bps=bps)
            else:
                result.update(kind="amount_off", amount_minor=amounts[benefit[2]])
            if benefit[3] and benefit[3] != "off":
                result["kind"] = "cashback"
                restrictions.append("noncash")
            elif benefit[4] in (" on shipping", " shipping", " on delivery"):
                result["kind"] = "shipping_discount"
            elif benefit[1]:
                result["kind"] = benefit[1]
            elif quantity:
                result["kind"] = "quantity"
    if restrictions:
        result["restrictions"] = restrictions
    return result


def _unique(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError
    return result


def _invalid_constant(_):
    raise ValueError


def _objects(value):
    if isinstance(value, list) and len(value) > 24:
        return
    for node in value if isinstance(value, list) else [value]:
        if isinstance(node, dict) and not {"validFrom", "validThrough", "priceValidUntil",
                                           "startDate", "endDate", "expiresAt"} & node.keys():
            yield node


def normalize_shipping(offers: list[dict]) -> list[dict]:
    """Collapse contradictory cutoffs to unknown. Never pick among different qualifying amounts or audiences."""
    shipping = [o for o in offers if o.get("kind") == "free_shipping"]
    if len(shipping) < 2:
        return offers[:8]
    rest = [o for o in offers if o.get("kind") != "free_shipping"]
    # The same threshold with an explicit matching market in one copy may
    # only be repeated with the narrower qualification. Never drop it.
    if len({o.get("threshold_minor") for o in shipping}) > 1:
        return rest[:8]
    result = dict(shipping[0])
    qualifiers = {tuple(o.get("restrictions", ())) for o in shipping}
    if len(qualifiers) > 1:
        if qualifiers != {(), ("region",)} or "threshold_minor" not in result:
            return rest[:8]
        result["restrictions"] = ["region"]
    if any(o.get("boundary") != result.get("boundary") for o in shipping[1:]):
        result["boundary"] = "unknown"
    rest.insert(offers.index(shipping[0]), result)
    return rest[:8]


_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_BREAK = {"article", "aside", "br", "div", "footer", "header", "h1", "h2", "h3", "li", "p", "section",
          "table", "ul", "tr", "form"}
_SCHEMA = ("https://schema.org", "https://schema.org/", "http://schema.org", "http://schema.org/")
_VARIANT_KEYS = ("sku", "variant_id", "variantId")
_URL_KEYS = ("url", "@id", "product_url", "productUrl")
_UNREPRESENTED_TERMS = {
    "availabilityStarts", "availabilityEnds", "eligibleCustomerType", "eligibleQuantity",
    "eligibleRegion", "ineligibleRegion", "eligibleTransactionVolume", "validForMemberTier",
    "requiresSubscription", "requiresCode", "couponCode", "coupon_code", "discountCode", "code",
    "conditions", "terms", "termsAndConditions", "restrictions", "minimumSpend", "minimumQuantity",
}


class _Page(HTMLParser):
    def __init__(self, currency, market, exponent, product_url, variant_id):
        super().__init__()
        self.currency, self.market, self.exponent = currency, market, exponent
        self.product_url, self.variant_id = product_url, variant_id
        self.matching_offers = []
        self.shipping_conflict = False
        self.offers = []
        self.line = ""
        self.lines = []
        self.block = blocks.Block("root")
        self.page_titles = set()
        self.now = datetime.now(timezone.utc)
        self.skip = []
        self.script = None
        self.remaining = 1500

    def add(self, offer):
        if not offer or offer in self.offers:
            return
        if offer["kind"] == "free_shipping":
            if not self.shipping_conflict:
                self.offers = normalize_shipping(self.offers + [offer])
                self.shipping_conflict = not any(o["kind"] == "free_shipping" for o in self.offers)
        elif len(self.offers) < 8:
            self.offers.append(offer)

    def text_offer(self, text):
        if self.remaining <= 0 or not isinstance(text, str) or len(text) > 400:
            return
        self.remaining -= 1
        try:
            offer = _offer(text, self.currency, self.market, self.exponent)
            if offer == {"kind": "free_shipping"} and "on all orders" not in text.lower():
                # A teaser alone is not a shipping policy. Preserve its conflict
                # with a different threshold rather than choosing one by order.
                self.shipping_conflict = True
                self.offers = [o for o in self.offers if o["kind"] != "free_shipping"]
                return
            self.add(offer)
        except ValueError:
            pass

    def flush(self):
        if self.line.strip():
            if len(self.lines) >= 1500:
                raise ValueError("Promotion parsing budget exhausted")
            # Retain a disqualifying marker rather than joining an offer across
            # a long line, which might have contained the missing terms.
            text = " ".join(self.line.split()) if len(self.line) <= 400 else "*"
            if self.block.tag == "h1":
                self.page_titles.add(text.lower())
            self.lines.append((text, self.block))
        self.line = ""

    def handle_starttag(self, tag, attrs):
        if self.skip:
            # Descendants need not have explicit closing tags (li, p, SVG).
            # Only balance nested occurrences of the suppressed container.
            if tag == self.skip[0]:
                self.skip.append(tag)
            return
        if tag in _BREAK:
            self.flush()
        if tag == "meta":
            data = dict(attrs)
            if data.get("property") == "og:title" and len(data.get("content") or "") <= 255:
                self.page_titles.add(re.split(r" [|—–] ", data.get("content") or "", 1)[0].lower())
        if tag in _VOID:
            return
        data = dict(attrs)
        hidden = (len(data) != len(attrs) or blocks.ignore(
            tag, data, self.now, self.market, self.product_url, self.variant_id, tier=bool(self.block.tier)))
        if tag == "script" or hidden:
            self.skip.append(tag)
            if not hidden and tag == "script" and "src" not in data:
                self.script = data.get("type")
        elif tag in _BREAK:
            self.block = blocks.new_block(tag, data, self.block)
        elif tag in ("td", "th", "a", "button"):
            self.line += " "

    def handle_endtag(self, tag):
        if self.skip:
            if self.skip[-1] == tag:
                self.skip.pop()
                if tag == "script":
                    self.script = None
        elif tag in _BREAK:
            self.flush()
            if self.block.tag == tag:
                self.block = self.block.parent

    def handle_data(self, data):
        if not self.skip:
            if len(self.line) <= 400:
                self.line += data[:401]
            return
        if (not self.remaining or self.script not in ("application/ld+json", "application/json")
                or len(data) > 65536):
            return
        self.remaining -= 1
        try:
            doc = json.loads(data, object_pairs_hook=_unique, parse_float=str, parse_constant=_invalid_constant)
            if self.script == "application/json":
                if isinstance(doc, dict) and self.matches(doc):
                    for item in _objects(doc.get("promotions")):
                        if (set(item) <= {"active", "market", "currency", "headline", *_URL_KEYS, *_VARIANT_KEYS}
                                and (not self.product_url or any(k in item for k in _URL_KEYS + _VARIANT_KEYS))
                                and item.get("active") is True and item.get("market") == self.market
                                and item.get("currency") == self.currency and self.matches(item)):
                            self.text_offer(item.get("headline"))
                return
            for root in _objects(doc):
                if _UNREPRESENTED_TERMS.intersection(root) or "@context" in root and root["@context"] not in _SCHEMA:
                    continue
                for product in _objects(root.get("@graph", root)):
                    if product.get("@type") != "Product" or not self.matches(product):
                        continue
                    choices = product.get("offers")
                    for offer in _objects(choices):
                        if (offer.get("@type") != "Offer" or offer.get("priceCurrency") != self.currency
                                or not self.matches(offer) or "itemOffered" in offer):
                            continue
                        # Never assign an unbound Product (a recommendation, for example) to this pick.
                        if self.product_url and not any(k in node for node in (product, offer)
                                                        for k in _URL_KEYS + _VARIANT_KEYS):
                            continue
                        # A sole remaining sibling after filtering the others is not proof of this variant.
                        if (isinstance(choices, list) and len(choices) > 1
                                and not any(k in offer for k in _VARIANT_KEYS)
                                and not (self.product_url and self.variant_id
                                         and offer.get("url") == f"{self.product_url}?variant={self.variant_id}")):
                            continue
                        if len(self.matching_offers) < 2:
                            self.matching_offers.append(offer)
        except (ValueError, RecursionError):
            pass

    def matches(self, node):
        """Every declared identity must agree. Ignore unknown URL selectors and stock states."""
        if (_UNREPRESENTED_TERMS.intersection(node)
                or "@context" in node and node["@context"] not in _SCHEMA
                or "availability" in node and node["availability"] not in (
                    "InStock", "https://schema.org/InStock", "http://schema.org/InStock")):
            return False
        for key in _VARIANT_KEYS:
            if key in node and (type(node[key]) not in (str, int) or str(node[key]) != self.variant_id):
                return False
        for key in _URL_KEYS:
            if key not in node:
                continue
            ref = node[key]
            if not isinstance(ref, str) or not self.product_url:
                return False
            if key == "@id":
                ref = re.sub(r"#(?:product|offer)$", "", ref, flags=re.I)
            if ref != self.product_url and not (self.variant_id and ref == f"{self.product_url}?variant={self.variant_id}"):
                return False
        return True

    def finish(self):
        self.flush()
        tiers = {}
        title = next(iter(self.page_titles)) if len(self.page_titles) == 1 else None
        for i, (text, block) in enumerate(self.lines):
            if block.tier and not block.unknown_form:
                tiers.setdefault(block.parent, []).append((text, block))
                continue
            if re.search(r"free (?:standard )?shipping .*?\b(?:over|above) (?:us)?\$\d+(?:\.\d+)?\+", text, re.I):
                self.shipping_conflict = True
                self.offers = [o for o in self.offers if o["kind"] != "free_shipping"]
            if blocks.incomplete(self.lines, i):
                continue
            category = blocks.category_offer(text, title)
            if category:
                self.add(category)
            else:
                self.text_offer(text)
        for rows in tiers.values():
            for tier in blocks.tier_rows(rows, self.currency):
                self.add(tier)
        # Multiple matching offers in one graph or across scripts are ambiguous.
        if len(self.matching_offers) == 1:
            offer = self.matching_offers[0]
            self.text_offer(offer.get("description"))
            for detail in _objects(offer.get("shippingDetails")):
                self.shipping(detail)
        return self.offers

    def shipping(self, detail):
        destination = detail.get("shippingDestination")
        if (detail.get("@type") != "OfferShippingDetails" or detail.get("doesNotShip")
                or _UNREPRESENTED_TERMS.intersection(detail)
                or not isinstance(destination, dict) or destination.get("addressCountry") != self.market
                or set(destination) - {"@type", "addressCountry", "addressRegion", "postalCode"}):
            return
        rate = detail.get("shippingRate")
        if (not isinstance(rate, dict) or rate.get("currency") != self.currency
                or set(rate) - {"@type", "currency", "value"}
                or not isinstance(rate.get("value"), (str, int))
                or not re.fullmatch(r"0(?:\.0{1,2})?", str(rate.get("value")))):
            return
        hint = {"kind": "free_shipping", "restrictions": ["region"]}
        if "freeShippingThreshold" in detail:
            minimum = detail["freeShippingThreshold"]
            if (not isinstance(minimum, dict) or minimum.get("currency") != self.currency
                    or set(minimum) - {"@type", "currency", "value"}):
                return
            hint.update(threshold_minor=_minor(minimum.get("value"), self.exponent), boundary="unknown")
        self.add(hint)


def _in_page_currency(offers, text, currency):
    """A page can be served in another currency than the price read beside it, and its bare "$" is then not ours.
    When the page states any other currency, or converts its prices, no amount on it is passed on. Offers without an
    amount stand."""
    if (any(key.endswith("_minor") for offer in offers for key in offer)
            and (page_currency.stated(text) - {"", currency} or page_currency.converted(text))):
        return [offer for offer in offers if not any(key.endswith("_minor") for key in offer)]
    return offers


def extract(html: str | bytes, currency: str, market: str, *, product_url=None, variant_id=None) -> list[dict]:
    """Unsupported, malformed or ambiguous content supplies no evidence of a discount."""
    return read_page(html, currency, market, product_url=product_url, variant_id=variant_id)[0]


def read_page(html: str | bytes, currency: str, market: str, *, product_url=None,
              variant_id=None) -> tuple[list[dict], list[str]]:
    """The offers, and the visible lines they were read from. The lines are merchant text for server-side checks
    only (promotion_codes): never return, log or store them."""
    exponent = agreed_minor_exponent(currency)
    if (not isinstance(html, (str, bytes)) or len(html) > 2 * 1024 * 1024 or exponent is None
            or not isinstance(market, str) or not re.fullmatch("[A-Z]{2}", market)
            or (market_or_none(market) or {}).get("currency") != currency):
        return [], []
    try:
        text = html.decode("utf-8") if isinstance(html, bytes) else html
        if text.count("<") > 20000:
            return [], []
        page = _Page(currency, market, exponent, product_url, variant_id)
        page.feed(text)
        page.close()
        return _in_page_currency(page.finish(), text, currency), [line for line, _ in page.lines]
    except (AssertionError, ValueError, RecursionError):
        return [], []
