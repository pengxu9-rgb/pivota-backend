"""services/payment_method_names: what a shopper paid with at the store, as names from a fixed list.

The callers (the Shopify orders/paid webhook, the Shopify and WooCommerce pollers) and the closer's
metadata are covered in their own files, through those callers; this file pins the mapping itself.
"""
from services import payment_method_names as pm


def test_shopify_gateway_names_map_in_store_order_and_dedupe():
    order = {"payment_gateway_names": ["gift_card", "shopify_payments", "Shopify Payments ", "paypal"]}
    assert pm.from_shopify_order(order) == (
        ["gift_card", "shopify_payments", "paypal"],
        ["gift_card", "shopify_payments", "paypal"],
    )


def test_shopify_payments_is_not_split_into_wallets():
    assert pm.from_shopify_order({"payment_gateway_names": ["shopify_payments"]})[0] == ["shopify_payments"]


def test_a_merchant_display_name_maps_but_is_not_kept_as_a_gateway():
    methods, gateways = pm.from_shopify_order({"payment_gateway_names": ["Cash on Delivery (COD)"]})
    assert methods == ["manual"] and gateways == []


def test_an_unknown_gateway_is_other_and_kept_as_its_short_id():
    assert pm.from_shopify_order({"payment_gateway_names": ["acme-pay"]}) == (["other"], ["acme-pay"])


def test_an_app_gateway_naming_a_method_maps_to_it():
    assert pm.from_shopify_order({"payment_gateway_names": ["klarna_us_checkout"]})[0] == ["klarna"]
    assert pm.from_woo_order({"payment_method": "wc_afterpay_gateway"})[0] == ["afterpay"]


def test_bogus_is_a_test_order():
    assert pm.from_shopify_order({"payment_gateway_names": ["bogus"]})[0] == ["test_gateway"]


def test_woo_reads_the_gateway_id_never_the_title():
    order = {"payment_method": "ppcp-gateway", "payment_method_title": "PayPal (ask for Kim)", "billing": {"email": "x@example.test"}}
    assert pm.from_woo_order(order) == (["paypal"], ["ppcp-gateway"])
    assert pm.from_woo_order({"payment_method": "stripe"}) == (["card"], ["stripe"])
    assert pm.from_woo_order({"payment_method": "stripe_link"})[0] == ["link"]


def test_absent_or_malformed_fields_give_nothing():
    for order in (None, [], {}, {"payment_gateway_names": "shopify_payments"}, {"payment_gateway_names": [None, 7, ""]}):
        assert pm.from_shopify_order(order) == ([], [])
    for order in (None, {}, {"payment_method": ""}, {"payment_method": 5}, {"payment_method": "x" * 300}):
        assert pm.from_woo_order(order) == ([], [])


def test_bounded_to_four_each():
    names = [f"acme{i}" for i in range(10)] + ["paypal", "klarna", "affirm", "sezzle", "gift_card"]
    methods, gateways = pm.from_shopify_order({"payment_gateway_names": names})
    assert len(methods) == 4 and len(gateways) == 4
    assert methods[0] == "other"


def test_clean_keeps_only_listed_names_and_short_ids():
    methods, gateways = pm.clean(
        ["paypal", "Visa ending 4242", "paypal", "card", 5, "shop_pay_installments", "klarna", "affirm"],
        ["stripe", "kim@example.test", "x" * 65, "STRIPE", "stripe", None],
    )
    assert methods == ["paypal", "card", "shop_pay_installments", "klarna"]
    assert gateways == ["stripe"]
    assert pm.clean(None, None) == ([], [])


def test_every_mapped_value_is_a_listed_method():
    for table in (pm._SHOPIFY, pm._WOO):
        assert set(table.values()) <= pm.METHODS
    assert {name for _, name in pm._CONTAINS} <= pm.METHODS


def test_a_spaced_display_name_never_becomes_a_gateway_id():
    """`_norm` turns spaces into `_`; a merchant's display name can carry a person's name or number."""
    for raw, method in (
        ("Bank Transfer to Jane Example", "other"),
        ("Zelle 5551234567", "other"),
        ("Venmo\tKim Example", "other"),
        ("PayPal for Jane Example", "paypal"),
    ):
        methods, gateways = pm.from_shopify_order({"payment_gateway_names": [raw]})
        assert methods == [method] and gateways == [], raw
        assert pm.from_woo_order({"payment_method": raw}) == ([method], []), raw


def test_a_gateway_id_with_a_long_number_or_a_newline_inside_is_not_kept():
    for raw in ("zelle5551234567", "acct_12345678", "acme-pay\nkim"):
        assert pm.from_shopify_order({"payment_gateway_names": [raw]})[1] == [], raw
    # Read from an order, the edges are stripped first; the writer's check (clean) takes no newline at all.
    assert pm.from_shopify_order({"payment_gateway_names": ["acme-pay\n"]})[1] == ["acme-pay"]
    assert pm.from_shopify_order({"payment_gateway_names": ["acme_pay_v2025"]})[1] == ["acme_pay_v2025"]


def test_clean_refuses_anything_but_a_list_or_tuple():
    assert pm.clean("paypal", "stripe") == ([], [])
    assert pm.clean(5, 7) == ([], [])
    assert pm.clean({"paypal": 1}, {"stripe": 1}) == ([], [])
    assert pm.clean(("paypal",), ("stripe",)) == (["paypal"], ["stripe"])
    assert pm.clean(["paypal"], ["stripe\n", "zelle_5551234567", "bank_transfer_to_jane"]) == (["paypal"], ["bank_transfer_to_jane"])
