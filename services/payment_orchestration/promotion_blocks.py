"""Bounded, local HTML evidence for the conditional promotion reader.

A banner is not an invitation to search the rest of a page for a missing
qualifier. In particular, price components, menu labels and cart messages are
not independent offers. Nothing from this module is returned as merchant text.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re


_SKIP = {"style", "noscript", "template", "iframe", "textarea", "svg", "del", "s", "strike", "select",
         "title", "nav", "footer", "dialog", "menu", "label", "option"}
_IGNORE = re.compile(
    r"review|testimonial|recommend|upsell|related|cross[-_ ]?sell|recently[-_ ]?viewed|also[-_ ]?bought|"
    r"newsletter|klaviyo|navigation|(?:^|[-_ ])(?:menu|drawer|mini-?cart|(?<!add-to-)cart|popup|lightbox|faq|"
    r"success|swatch|variant|wishlist|product[-_ ]?(?:card|tile|item)|sale-price|compare-at|"
    r"percent[-_]saving|price[-_]+sav(?:ing|ed)|discount-badge|price-box|price-section|"
    r"custom-badge|product-accordion|markdown)(?:$|[-_ ])|"
    r"(?:^|\s)(?:nav|modal|(?:secondary|primary|mobile)[-_]nav)(?:$|[-_ ])",
    re.I,
)
# Match tokens, not fragments like overflow-hidden or a responsive md:tw-hidden.
_HIDDEN = re.compile(r"(?:^|\s)(?:!?hidden|hide|tw-hidden|visually-hidden|sr-only|d-none|is-hidden|"
                     r"invisible|opacity-0|u-hidden)(?=\s|$)", re.I)
_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|"
                    r"opacity\s*:\s*0(?:\.0+)?(?:\s*!important)?\s*(?:;|$)", re.I)
_DATE = re.compile(r"data-(?:message-|promo(?:tion)?-|offer-)?(start|end|expire)s?(?:-at|-date|-time)?$")


def ignore(tag, data, now: datetime, market, product_url, variant_id, *, tier=False):
    label = " ".join((tag, data.get("class") or "", data.get("id") or ""))
    if (tag in _SKIP or "hidden" in data or "inert" in data
            or (data.get("aria-hidden") or "").strip().lower() == "true"
            or (data.get("data-active") or "").lower() in ("0", "false")
            or (data.get("role") or "").lower() in ("menuitem", "menu", "navigation", "dialog")
            or tag == "details" and "open" not in data
            or _STYLE.search(data.get("style") or "") or _HIDDEN.search(label)
            or tag not in ("body", "html", "header") and _IGNORE.search(label)
            or not tier and "price" in label.lower().split()
            or tag == "form" and re.search(r"login|register|newsletter|search|subscribe|signup",
                                             data.get("action") or "", re.I)
            or {"data-requires-code", "data-promo-code", "data-minimum-spend", "data-requires-membership",
                "data-coupon-code", "data-exclusions", "data-customer-group"}.intersection(data)):
        return True
    if "data-locale" in data:
        locale = (data["data-locale"] or "").replace("_", "-").upper()
        if locale != "ALL" and not locale.endswith("-" + market):
            return True
    for attr, value in data.items():
        if value and (match := _DATE.fullmatch(attr)):
            try:
                when = datetime.fromisoformat(value)
                if when.tzinfo is None or (now < when) == (match[1] == "start"):
                    return True
            except (ValueError, OverflowError):
                return True
        if attr in ("data-variant-id", "data-sku") and variant_id and value != variant_id:
            return True
        if attr == "data-product-id" and variant_id and value != variant_id:
            # Some PDP roots identify the parent separately from the selected
            # variant. Require exact corroboration from this page's path.
            path = "/" + product_url.split("/", 3)[-1] if product_url else ""
            handle = data.get("data-product-handle")
            if not path or not (data.get("data-url") == path or handle and path == "/products/" + handle):
                return True
        if attr == "data-product-url" and product_url and value != product_url:
            return True
        if attr == "href" and tag == "a" and product_url and value and re.search(r"/(?:products?|p)/", value):
            path = "/" + product_url.split("/", 3)[-1]
            if value not in (path, product_url):
                return True
    return False


@dataclass(eq=False, slots=True)
class Block:
    tag: str
    parent: Block | None = None
    tier: str | None = None
    unknown_form: bool = False


def new_block(tag, data, parent):
    label = data.get("class") or ""
    tier = parent.tier
    if tag == "ul" and "prices-tier" in label.split():
        tier = "list"
    elif tag == "table":
        tier = "table" if "pricing" in label.split() else None
    unknown_form = parent.unknown_form or (tag == "form" and "product" not in label
                                          and not data.get("data-product-id") and data.get("action") != "/cart/add")
    return Block(tag, parent, tier, unknown_form)


# A separate line can constrain an apparent offer. A missing or unknown term
# must never turn it into a broader promotion. Limit comparisons to adjacent
# lines from the same component. Do not join two independent offers.
_CONDITION = re.compile(
    r"^(?:[*†‡]|(?:with |use |enter |using )?(?:promo |coupon |discount )?code\b|"
    r"(?:for )?(?:members?|subscribers?|new customers?|first (?:orders?|purchases?)|subscriptions?)\b|"
    r"(?:sign up|subscribe|excludes?|excluding|except|only|when|on orders?|orders?|over|minimum|"
    r"requires?|eligible|not |no |must |expires?|expired|ends?|valid|on select|up to|in-store|"
    r"(?:on )?pick[- ]?up|with|using|on eligible|(?:see )?terms|exclusions apply|"
    r"through|until|cannot|(?:for )?sms|selected|continental|contiguous|except|excluding)\b|"
    r"\$[\d.]+\+|(?:your |on your )?first order$)|\bonly[.!]?$", re.I,
)
_PRICE = re.compile(r"^(?:regular |original |sale |list |now |was |compare at )?(?:price[: ]+)?"
                    r"(?:US\s*)?\$[\d.,]+$", re.I)
_DISCOUNT = re.compile(r"^(?:get |save |take )?(?:\d+(?:\.\d+)?%|\$[\d.]+)(?: off)?[!.]?$", re.I)


def incomplete(lines, index):
    line, group = lines[index]
    if group.unknown_form and "first subscription order" not in line.lower():
        return True
    # Price badges are frequently titled "Save" even when the current item
    # price already includes the markdown. A bare one has no extra terms.
    if line.lower().startswith("save ") and _DISCOUNT.fullmatch(line):
        return True
    for other in (index - 1, index + 1):
        if not 0 <= other < len(lines):
            continue
        text, block = lines[other]
        if not (block is group or block is group.parent or group is block.parent or block.parent is group.parent
                or block.parent and block.parent.parent is group.parent
                or group.parent and group.parent.parent is block.parent):
            continue
        if _DISCOUNT.fullmatch(line) and (_PRICE.fullmatch(text) or _DISCOUNT.fullmatch(text)
                                          and ("%" in text) != ("%" in line)):
            return True
        if _CONDITION.search(text):
            return True
        if ("code" in line.lower() and "code" in text.lower() and text[:12].lower() == line[:12].lower()
                and len(text) > len(line)):
            return True
        if re.search(r"\bcode\b", line, re.I) and _DISCOUNT.fullmatch(text):
            return True
    return False


def category_offer(line, title):
    """Only admit explicit category limits matching the item noun in the
    page heading. Keep the exclusion marker and never send the category."""
    if not title:
        return
    text = line.lower().rstrip("!.")

    def same_item(noun):
        return re.search(r"\b" + re.escape(noun) + r"s?(?: bar)?$", title.lower())

    shipping = re.fullmatch(r"free shipping worldwide for ([a-z]{3,24})s(?: and ([a-z]{3,24})s)?"
                             r"(?: in our (?:shop|store))?", text)
    if shipping and any(same_item(noun) for noun in shipping.groups() if noun):
        return {"kind": "free_shipping", "restrictions": ["exclusions"]}
    bogo = re.fullmatch(r"buy ([1-9]\d{0,3}) get 1 free (?:on )?all ([a-z]{3,24})s "
                        r"with code [\w-]{2,32}(?: at checkout)?", text)
    if bogo and same_item(bogo[2]):
        return {"kind": "bogo", "minimum_quantity": int(bogo[1]), "restrictions": ["code", "exclusions"]}


def tier_rows(lines, currency):
    """Only accept an entire increasing price-break schedule. Never project
    a selling price as a saving. Quantity-only is the v1 representation."""
    if currency != "USD" or not 2 <= len(lines) <= 24:
        return []
    if lines[0][1].tier == "table":
        if not re.fullmatch(r"price break unit price \((?:US\$|USD)\)", lines[0][0], re.I):
            return []
        pattern = re.compile(r"(?P<qty>\d{1,5}) (?P<price>\d{1,7}\.\d{2})")
        lines = lines[1:]
    else:
        pattern = re.compile(r"\$(?P<price>\d{1,7}\.\d{2})\s*\|\s*(?P<qty>\d{1,5})\+ units", re.I)
    previous, price, result = 0, 10**9 + 1, []
    for text, _ in lines:
        match = pattern.fullmatch(text)
        if not match:
            return []
        qty, unit = int(match["qty"]), int(match["price"].replace(".", ""))
        if not previous < qty <= 10000 or not 0 < unit < price:
            return []
        previous, price = qty, unit
        if qty > 1:
            result.append({"kind": "quantity", "minimum_quantity": qty})
    return result if len(result) >= 2 else []
