"""Read a Magento grouped table only with matching per-child JSON-LD. No cart actions."""
from services.payment_orchestration.storefront_contract import VerificationError, native_id, valid_item_id


class GroupedRows:
    """Keep product rows separate from recommendations, tier prices and other forms."""

    def __init__(self):
        self.closed = False
        self.in_row = False
        self.row = None
        self.rows = {}
        self.ids = set()

    def start(self, tag, a, duplicate):
        classes = (a.get("class") or "").split()
        if duplicate or tag in ("table", "form", "select", "textarea", "template"):
            raise VerificationError("product_ambiguous")
        if tag == "tr":
            if self.in_row:
                raise VerificationError("product_ambiguous")
            self.in_row = True
            if "grouped-simple" in classes:
                sku, key = a.get("data-product-sku"), a.get("data-product-id")
                if (not valid_item_id(sku) or not native_id(key) or key in self.ids
                        or sku in self.rows or len(self.rows) >= 100):
                    raise VerificationError("product_ambiguous")
                self.ids.add(key)
                self.row = self.rows[sku] = dict(key=key, title=a.get("data-product-title"),
                                                 brand=a.get("data-product-brand"))
            elif "data-product-sku" in a or "data-product-id" in a:
                raise VerificationError("product_ambiguous")
        if self.row is None:
            if tag == "input":
                raise VerificationError("product_ambiguous")
            return
        key = self.row["key"]
        if a.get("data-product-id", key) != key:
            raise VerificationError("variant_mismatch")
        if tag == "input":
            if ("qty" in self.row or a.get("name") != f"super_group[{key}]" or a.get("type") != "number"
                    or a.get("value") != "0" or a.get("min") != "0" or a.get("max", "1") != "1"
                    or "disabled" in a or "form" in a):
                raise VerificationError("product_ambiguous")
            self.row["qty"] = 0
        if "stock" in classes:
            if "available" not in classes or "unavailable" in classes or "stock" in self.row:
                raise VerificationError("out_of_stock")
            self.row["stock"] = True
        if (a.get("id") or "").startswith("product-price-"):
            if a["id"] != "product-price-" + key or "price" in self.row:
                raise VerificationError("price_unverified")
            self.row["price"] = a.get("data-product-price")

    def end(self, tag):
        if tag == "tr":
            if not self.in_row:
                raise VerificationError("product_ambiguous")
            self.row = None
            self.in_row = False
        elif tag == "table":
            self.closed = True

    def read(self, graph, og, variant, unit_price):
        roots = [n for n in graph.nodes if "children" in n]
        if (not self.closed or self.in_row or not self.rows or len(roots) != 1
                or set(roots[0]) != {"children"} or not isinstance(roots[0]["children"], list)
                or len(roots[0]["children"]) != len(self.rows)):
            raise VerificationError("product_ambiguous")
        if variant is None:
            if len(self.rows) != 1:
                raise VerificationError("product_ambiguous")
            variant = next(iter(self.rows))
        if variant not in self.rows:
            raise VerificationError("variant_mismatch")
        if (og.get("og:url") != [graph.url] or og.get("og:type") not in (["product.item"], ["product"])
                or og.get("product:availability") != ["in stock"]
                or og.get("og:availability", ["instock"]) != ["instock"]):
            raise VerificationError("product_metadata_invalid")
        prices = {}
        selected = None
        for item in roots[0]["children"]:
            if (not isinstance(item, dict) or item.keys() - {
                    "@type", "@context", "name", "sku", "productID", "inProductGroupWithID",
                    "description", "image", "aggregateRating", "brand", "offers", "acceptedPaymentMethod"}
                    or item.get("@type") != "Product" or item.get("@context") not in (
                        "https://schema.org", "https://schema.org/", "http://schema.org", "http://schema.org/")):
                raise VerificationError("product_ambiguous")
            sku, brand, offer = item.get("sku"), item.get("brand"), item.get("offers")
            if (not valid_item_id(sku) or sku in prices or sku not in self.rows or item.get("productID") != sku
                    or not isinstance(offer, dict) or offer.get("sku") != sku):
                raise VerificationError("variant_mismatch")
            row = self.rows[sku]
            if (not item.get("name") or og.get("og:title") != [item["name"]]
                    or not item.get("inProductGroupWithID")
                    or og.get("product:retailer_item_id") != [item["inProductGroupWithID"]]
                    or not row["brand"] or brand != {"@type": "Brand", "name": row["brand"]}
                    or og.get("product:brand") != [row["brand"]]
                    or not row["title"] or offer.get("name") not in (row["title"], row["title"] + " - " + row["brand"])):
                raise VerificationError("product_metadata_invalid")
            if offer.get("url") != graph.url:
                raise VerificationError("product_url_mismatch")
            if (offer.keys() - {"@type", "url", "name", "sku", "priceCurrency", "price", "availability",
                                "acceptedPaymentMethod"}
                    or offer.get("@type") not in ("Offer", "http://schema.org/Offer", "https://schema.org/Offer")):
                raise VerificationError("price_unverified")
            if (not row.get("stock") or row.get("qty") != 0
                    or offer.get("availability") not in ("InStock", "http://schema.org/InStock", "https://schema.org/InStock")):
                raise VerificationError("out_of_stock")
            prices[sku] = unit_price(offer)
            if prices[sku] != unit_price({"price": row.get("price"), "priceCurrency": "USD"}):
                raise VerificationError("price_unverified")
            if sku == variant:
                selected = dict(item, brand=row["brand"], name=offer["name"], offers=dict(offer, **{"@type": "Offer"}))
        # The parent's starting price can corroborate only the minimum, never the chosen SKU.
        if selected is None:
            raise VerificationError("variant_mismatch")
        if (og.get("product:price:currency") != ["USD"] or len(og.get("product:price:amount", [])) != 1
                or min(prices.values()) != unit_price({"price": og["product:price:amount"][0], "priceCurrency": "USD"})):
            raise VerificationError("price_unverified")
        return selected
