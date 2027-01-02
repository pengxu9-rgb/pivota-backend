"""Contradictory secondary declarations veto a preview. They cannot supply missing primary evidence."""
import json

from services.payment_orchestration import merchant_actions, shoplazza_identity, shopline_declarations
from services.payment_orchestration.storefront_contract import VerificationError


def _check(ok):
    if not ok:
        raise VerificationError("product_ambiguous")


def _positive(value):
    return type(value) is int and value > 0


def _unit(field, value):
    """Return False for unrecognized fields so nested records can use a closed schema."""
    if field in {"available", "availableforsale", "instock", "shelves", "published", "enabled"}:
        _check(value is True)
    elif field in {"hasmorevariants", "hasmore", "hasnextpage", "soldout", "allowoversold", "infinitestock",
                   "outofstock", "disabled", "showmembermark", "requiressellingplan", "loginrequired"}:
        _check(value is False)
    elif field in {"inventoryquantity", "stock", "stockquantity", "availablequantity", "quantityavailable"}:
        _check(_positive(value))
    elif field in {"minquantity", "minimumquantity", "quantitymin", "quantityincrement", "quantitystep"}:
        _check(_positive(value) and value == 1)
    elif field in {"maxquantity", "maximumquantity", "quantitymax"}:
        _check(value is None or _positive(value))
    elif field == "quantityrule":
        _check(isinstance(value, dict) and not value.keys() - {"min", "increment", "max"})
        for key, bound in value.items():
            _unit({"min": "minquantity", "increment": "quantityincrement", "max": "maxquantity"}[key], bound)
    elif field == "quantitypricebreaks":
        _check(value is None or value == [])
    elif shoplazza_identity.market_field(field):
        shoplazza_identity.require_market(field, value)
    else:
        return False
    return True


def require_single_unit(record):
    """Honor explicit stock, pagination and order constraints on the surrounding product too."""
    for key, value in record.items():
        _unit(shoplazza_identity.field_name(key), value)


def _sku_claims(node, product, only, metadata):
    _check(isinstance(node, dict))
    merchant_actions.require_variant_count(node, 1)
    shopline_declarations.check_record(node, product["id"], only["id"])
    for key, value in node.items():
        field = shoplazza_identity.field_name(key)
        if key in metadata or _unit(field, value) or field in merchant_actions.VARIANT_COUNTS:
            continue
        if field in {"sku", "itemno", "variantsku"}:
            _check(value == only["sku"])
        elif field in {"skuid", "skuseq", "variantid", "selectedskuid", "selectedvariantid"}:
            _check(value == only["id"])
        elif field in {"productid", "spuseq", "productseq", "parentid"}:
            _check(value == product["id"])
        elif field in {"price", "skuprice", "unitprice", "saleprice", "discountprice"}:
            _check(_positive(value) and value == only["price"])
        elif field in {"brand", "vendor"}:
            _check(value == product["vendor"])
        elif field == "discount":
            _check(type(value) is int and value == 0)
        elif field == "hidden":
            _check(value is False)
        else:
            raise VerificationError("product_ambiguous")


def _translations_match(record, key, expected):
    if key in record:
        labels = record[key]
        _check(isinstance(labels, dict))
        for locale, text in labels.items():
            _check(isinstance(text, str) and text.strip())
            if locale.lower().replace("_", "-") in {"en", "en-us"}:
                _check(text == expected)


def sole_sku(product, only, sku):
    """A group, value and row reference all describe the same ordered option."""
    _check(isinstance(sku["skuList"], list))
    row, = sku["skuList"]
    _check(row["skuId"] == only["id"] and row["productId"] == product["id"])
    _sku_claims(sku, product, only, {"skuList", "skuAttributeMap"})
    _sku_claims(row, product, only, {"skuAttributeIds", "originPrice", "weight", "weightUnit", "imageList",
                                     "imageBeanList", "barcode"})
    if "skuAttributeMap" not in sku:
        _check("skuAttributeIds" not in row)
        return
    groups = sku["skuAttributeMap"]
    values = only["options"]
    _check(isinstance(groups, dict) and len(groups) == len(values))
    refs = row.get("skuAttributeIds")
    if "skuAttributeIds" in row:
        _check(isinstance(refs, list) and len(refs) == len(groups))
    seen = set()
    names = product.get("options")
    for index, (group_id, group) in enumerate(groups.items()):
        _check(group_id.strip())
        _sku_claims(group, product, only, {"skuAttributeValueMap", "defaultName", "attributeWeight", "skuAttributeName"})
        if "defaultName" in group:
            name = group["defaultName"]
            _check(isinstance(name, str) and name.strip())
            if names:
                _check(name == (names[index] if isinstance(names[index], str) else names[index]["name"]))
        _translations_match(group, "skuAttributeName", group.get("defaultName"))
        (value_id, option), = group["skuAttributeValueMap"].items()
        _check(value_id.strip() and value_id not in seen)
        seen.add(value_id)
        _sku_claims(option, product, only, {"defaultValue", "attributeValueWeight", "value", "imgUrl"})
        _check(option["defaultValue"] == values[index])
        _translations_match(option, "value", values[index])
        if refs is None:
            continue
        ref = refs[index]
        if isinstance(ref, dict):
            _sku_claims(ref, product, only, {"id", "valueId", "attributeWeight", "attributeValueWeight"})
            _check(ref["id"] == group_id and ref["valueId"] == value_id)
            for key, source in (("attributeWeight", group), ("attributeValueWeight", option)):
                if key in ref:
                    _check(_positive(ref[key]) and ref[key] == source[key])
        else:
            _check(ref == value_id)


# Only metadata seen on the reviewed product schema. Validate commercial fields separately.
_PRODUCT = frozenset("""
id title vendor vendor_url has_only_default_variant requires_shipping taxable inventory_policy inventory_tracking
handle spu note need_variant_image fake_sales display_fake_sales independent_seo updated_at created_at mixed_wholesale
product_type tags price_min price price_max compare_at_price_min compare_at_price compare_at_price_max retail_price_min
retail_price_max url published_at sales image options variants images redirect redirect_url bind_collection_ids
retail_price price_varies off_ratio flashsale_info wholesale_price selected_variant_id
""".split())


def picker_parent(product, selected):
    """Require secondary option lists and selected-row copies to describe the same matrix."""
    for key, value in product.items():
        field = shoplazza_identity.field_name(key)
        if key in _PRODUCT or field in merchant_actions.VARIANT_COUNTS or _unit(field, value):
            continue
        if field in {"selectedvariant", "selectedorfirstavailablevariant"}:
            # JSON distinguishes numbers from booleans even when Python equality would not.
            _check(json.dumps(value, sort_keys=True) == json.dumps(selected, sort_keys=True))
        elif field in {"optionswithvalues", "optionsbyname"}:
            groups = product["options"]
            _check(len(value) == len(groups))
            for index, group in enumerate(groups):
                other = value[index] if field == "optionswithvalues" else value[group["name"]]
                _check(other["name"] == group["name"] and other["values"] == group["values"]
                       and other.get("selected_value", selected["options"][index]["value"])
                       == selected["options"][index]["value"]
                       and all(other[k] == group[k] for k in other if k != "selected_value"))
        else:
            raise VerificationError("product_ambiguous")


def flash_terms(node, parent, selected, store, minor):
    """Inactive Shoplazza flash templates carry zero campaign counters, not unit stock."""
    from services.payment_orchestration import read_microdata

    flash = node.get("flashsale_info", {})
    _check(isinstance(flash, dict))
    for key, value in flash.items():
        field = shoplazza_identity.field_name(key)
        if key in {"quantity", "discount_stock", "discount_quantity", "limit_buy", "limit_time", "user_limit_buy",
                   "starts_at", "ends_at", "discount_sales"}:
            _check(type(value) is int and value == 0)
        elif key in {"discount_id", "allocation_method", "properties", "allow_oversold"}:
            _check(value == "")
        elif key in {"is_need_split", "use_before_price"}:
            _check(value is False)
        elif field in {"productid", "parentid"}:
            _check(value in ("", parent))
        elif field in {"variantid", "skuid", "selectedvariantid"}:
            _check(value == selected["id"])
        elif field == "sku":
            _check(value == selected["sku"])
        elif field in {"discountprice", "price", "unitprice", "saleprice"}:
            _check(read_microdata._price(value) == minor)
        elif field in {"shopid", "sellerid", "merchantid", "storeid", "ownerid"}:
            _check(store is not None)
            shoplazza_identity.require_store_field(field, value, store)
        elif not _unit(field, value):
            _check(key in {"compare_at_price", "before_price", "discount_sales_rate", "customary_saved_price",
                           "customary_off_ratio", "discount_saved_price", "discount_off_ratio", "title",
                           "color_setting_promotional_copy"})
