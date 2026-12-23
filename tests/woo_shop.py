"""A WooCommerce shop with one product that has options. It answers as WooCommerce's own source does, read on 2026-12-23
(services/payment_orchestration/woo_options.py names the files). An option's permalink comes from the option itself and
leaves out a choice at "any". The product's copy of the choices can be old (`cached`)."""
import email.utils
from urllib.parse import parse_qs, quote_plus

import httpx

API = "/wp-json/wc/store/v1/products"
COLOR = ("Color", "pa_color", {"deep-blue": "Deep Blue", "red": "Red &amp; White"})
SIZE = ("Size", "pa_size", {"small": "Small", "large": "Large"})


class Shop:
    """One variable product. `rows` is (ID, {permalink field: value}, price in cents or "", changes to its record)."""

    def __init__(self, host, attributes=(COLOR, SIZE), rows=None, **product):
        self.host, self.url = host, f"https://{host}/product/canvas-tote/"
        self.attributes, self.product, self.requests, self.cached, self.hidden = attributes, product, [], {}, set()
        self.rows = rows if rows is not None else [
            (11, {"attribute_pa_color": "deep-blue", "attribute_pa_size": "small"}, "2400", {}),
            (12, {"attribute_pa_color": "deep-blue", "attribute_pa_size": "large"}, "2950", {}),
            (13, {"attribute_pa_color": "red", "attribute_pa_size": "small"}, "2400", {"is_in_stock": False}),
            (14, {"attribute_pa_color": "red", "attribute_pa_size": "large"}, "2400", {"is_on_backorder": True})]

    def fields(self):
        return {name: "attribute_" + (taxonomy or key) for name, taxonomy, _, *rest in self.attributes
                for key in [rest[0] if rest else None]}

    def record(self, row):
        item, choices, price, changes = row
        query = "&".join(quote_plus(k) + "=" + quote_plus(v) for k, v in choices.items() if v)
        return {"id": item, "name": "Canvas Tote", "slug": f"canvas-tote-{item}", "parent": 10, "type": "variation",
                "variation": "", "permalink": self.url + ("?" + query if query else ""), "brands": [], "attributes": [],
                "variations": [], "has_options": False, "is_purchasable": price != "", "is_in_stock": True,
                "is_on_backorder": False, "is_password_protected": False, "sold_individually": False,
                "images": [{"id": 900, "src": f"https://{self.host}/main.jpg"}],
                "prices": {"price": price or "0", "currency_code": "USD", "currency_minor_unit": 2, "price_range": None},
                "add_to_cart": {"minimum": 1, "maximum": 9999, "multiple_of": 1}, **changes}

    def parent(self):
        fields = self.fields()
        return {"id": 10, "name": "Canvas Tote", "slug": "canvas-tote", "parent": 0, "type": "variable", "variation": "",
                "permalink": self.url, "has_options": True, "is_purchasable": True, "is_in_stock": True,
                "is_on_backorder": False, "is_password_protected": False,
                "brands": [{"id": 5, "name": "Demo Brand", "slug": "demo", "link": f"https://{self.host}/brand/demo/"}],
                "images": [{"id": 900, "src": f"https://{self.host}/main.jpg"}],
                "prices": {"price": "2400", "currency_code": "USD", "currency_minor_unit": 2,
                           "price_range": {"min_amount": "2400", "max_amount": "2950"}},
                "add_to_cart": {"minimum": 1, "maximum": 1},
                "attributes": [{"id": i, "name": name, "taxonomy": taxonomy, "has_variations": True,
                                "terms": [{"id": n, "name": text, "slug": slug} for n, (slug, text) in enumerate(terms.items())]}
                               for i, (name, taxonomy, terms, *_) in enumerate(self.attributes)]
                + [{"id": 0, "name": "Material", "taxonomy": None, "has_variations": False,
                    "terms": [{"id": 0, "name": "Cotton", "slug": "Cotton"}]}],
                "variations": [{"id": item, "attributes": [
                    {"name": name, "value": self.cached.get(item, choices).get(field) or None}
                    for name, field in fields.items()]} for item, choices, *_ in self.rows if item not in self.hidden],
                **self.product}

    def answer(self, request):
        assert request.method == "GET" and request.url.host == self.host
        assert not any(k in request.headers for k in ("cookie", "authorization"))
        self.requests.append(request.url.raw_path.decode())
        path, query = request.url.path, parse_qs(request.url.query.decode())
        records = {"10": self.parent(), **{str(r[0]): self.record(r) for r in self.rows}}
        if path == API and "slug" in query:
            body = [r for r in records.values() if r["slug"] == query["slug"][0]]
        elif path == API:
            assert query["type"] == ["variation"] and query["parent"] == ["10"] and int(query["per_page"][0]) <= 100
            keep = query["_fields"][0].split(",")
            body = [{k: v for k, v in r.items() if k in keep} for r in records.values() if r["type"] == "variation"]
            body = body[::-1][:int(query["per_page"][0])]  # Newest first, one page.
        else:
            body = records.get(path.removeprefix(API + "/"))
            if body is None:
                return httpx.Response(404, headers={"Date": email.utils.formatdate(usegmt=True),
                                                    "Content-Type": "application/json; charset=UTF-8"},
                                      stream=httpx.ByteStream(b'{"code":"woocommerce_rest_product_invalid_id"}'))
        return httpx.Response(200, headers={"Date": email.utils.formatdate(usegmt=True)}, json=body)
