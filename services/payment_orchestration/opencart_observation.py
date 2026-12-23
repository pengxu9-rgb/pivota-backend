"""Parse one OpenCart product panel. Never follow a link or submit a form."""
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit

from services.payment_orchestration.storefront_contract import native_id, VerificationError


_FOREIGN_CURRENCY = re.compile(r"\b(?:CAD|AUD|NZD|HKD|SGD|EUR|GBP|JPY|CNY|INR|MXN)\b", re.I)


def check(condition):
    if not condition:
        raise VerificationError("product_metadata_invalid")


class Panel(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.tags = []
        self.markers = set()
        self.fields = {}
        self.product_ids = []
        self.bases = []
        self.quantities = []
        self.hidden = []
        self.tiers = {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "base":
            check(len(a) == len(attrs))
            self.bases.append(a.get("href"))
        if tag == "h1":
            check("product-title" in classes and "info" in self.stack)
        marker = None
        if "product_page-right" in classes:
            check(not set(self.tags).intersection({"template", "noscript", "svg", "script"}))
            marker = "panel"
        elif "product-info" in classes:
            check(self.stack[-1:] == ["panel"])
            marker = "info"
        elif a.get("id") == "product":
            check(self.stack[-1:] == ["panel"])
            marker = "controls"
        elif "info" in self.stack:
            if tag == "h1":
                marker = "title"
            elif "price-section" in classes:
                marker = "prices"
            elif "product-section" in classes:
                marker = "details"
            elif tag == "li" and "details" in self.stack:
                marker = "line"
            elif tag == "span" and "price-new" in classes and "prices" in self.stack:
                marker = "amount"
        hidden = (len(a) != len(attrs) or "hidden" in a or (a.get("aria-hidden") or "").lower() == "true"
                  or bool({"hidden", "d-none", "hide"}.intersection(classes))
                  or bool(re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", a.get("style") or "", re.I)))
        if marker or "panel" in self.stack:
            check(len(a) == len(attrs) and not hidden and not any(self.hidden)
                  and tag not in ("template", "noscript"))
        if "prices" in self.stack:
            if "price-old" in classes:
                check(tag == "span" and marker is None and "old" not in self.fields)
                marker = "old"
            elif "reward-block" in classes:
                check(marker is None and "reward" not in self.stack)
                marker = "reward"
            if marker in ("old", "amount", "reward"):
                check(self.stack[-1] == "prices")
        if marker in ("panel", "info", "title", "prices", "details", "controls"):
            check(marker not in self.markers)
            self.markers.add(marker)
        if a.get("name") == "product_id":
            check("controls" in self.stack and tag == "input" and a.get("type") == "hidden")
            self.product_ids.append(a.get("value"))
        if "controls" in self.stack:
            check(tag not in ("select", "textarea") and not (a.get("name") or "").startswith(("option", "recurring")))
            if tag == "input":
                check(a.get("name") in ("product_id", "quantity"))
                if a["name"] == "quantity":
                    self.quantities.append(a.get("value"))
        if tag in ("img", "input", "link", "meta", "br", "hr", "wbr", "source", "area", "base",
                   "col", "embed", "track", "param"):
            check(not marker)
            return
        check(len(self.stack) < 192)
        if marker in ("title", "amount", "old", "line"):
            self.fields.setdefault(marker, []).append([])
        self.hidden.append(hidden)
        self.stack.append(marker)
        self.tags.append(tag)

    def handle_startendtag(self, tag, attrs):
        depth = len(self.stack)
        self.handle_starttag(tag, attrs)
        if len(self.stack) > depth:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if not self.stack:
            return
        if "panel" in self.stack:
            check(self.tags[-1] == tag)
        elif tag != self.tags[-1]:
            return
        self.tags.pop()
        self.hidden.pop()
        self.stack.pop()

    def handle_data(self, text):
        if not text.strip():
            return
        if "panel" in self.stack and "prices" not in self.stack:
            # Reject a second visible offer or contradicting currency beside the price block.
            check(not _FOREIGN_CURRENCY.search(text)
                  and not re.search(r"[$€£¥₹]|\b[0-9]+[.,][0-9]{2}\b", text))
        if "prices" in self.stack and not {"amount", "old"}.intersection(self.stack):
            # A separate wholesale schedule may coexist with the single-unit price.
            check("reward" in self.stack)
            tier = re.fullmatch(r"([1-9][0-9]{0,5}) or more (\$[0-9]{1,8}\.[0-9]{2})", text.strip())
            if tier:
                qty, amount = tier.groups()
                check(qty not in self.tiers)
                self.tiers[qty] = amount
            else:
                check(not _FOREIGN_CURRENCY.search(text)
                      and not re.search(r"[^A-Za-z ,&'-]|\b[A-Z]{3}\b", text.strip()))
        for field in ("title", "amount", "old", "line"):
            if field in self.stack:
                check(self.stack[-1] == field or (field == "line" and self.tags[-1] in ("a", "span")))
                self.fields[field][-1].append(text.strip())

    def parse(self, raw, url, canonical, wanted, currency):
        if currency != "USD":
            raise VerificationError("price_unverified")
        host = urlsplit(url).netloc
        origin = "https://" + host
        # OpenCart also serves the same slug under a category path.
        slug = url.rsplit("/", 1)[-1]
        check(slug and (canonical == [url] or
                        (urlsplit(url).path.count("/") == 2 and canonical == [origin + "/" + slug])))
        self.feed(raw.decode("utf-8"))
        self.close()
        check("panel" not in self.stack and self.bases in ([], [origin + "/"]))
        check(self.markers == {"panel", "info", "prices", "details", "title", "controls"})
        pid, = self.product_ids
        check(native_id(pid) and self.quantities == ["1"])
        (title,), = self.fields["title"]
        (price,), = [p for p in self.fields["amount"] if p]
        check(re.fullmatch(r"[$][0-9]{1,8}[.][0-9]{2}", price))
        check(self.tiers.get("1", price) == price)
        if "old" in self.fields:
            (old,), = self.fields["old"]
            check(re.fullmatch(r"\$[0-9]{1,8}\.[0-9]{2}", old))
        details = {}
        for key, value in self.fields["line"]:
            check(key in ("Product Code:", "Brand:", "Availability:") and key not in details)
            details[key] = value
        # This panel holds one product, and any option control in it was refused above. A link may leave the code out.
        code = details["Product Code:"]
        check(wanted in (None, code) and details["Availability:"] in ("In Stock", "Out Of Stock"))
        return title, code, pid, price[1:], details["Availability:"] == "In Stock", details["Brand:"]
