"""Synthetic Shopify API replies. Only a refused public product read may identify an access denial."""
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from routes import agent_commerce_reap
from services.payment_orchestration import product_read, shopify_link_evidence as live, store_fetch_budget as budget
from services.reap_agentic_purchase import PurchaseRefused


@pytest.mark.asyncio
@pytest.mark.parametrize("status,mode,expected", [
    (403, "read", "store_access_denied"),
    (403, "challenge", "store_access_denied"),
    (403, "prepare", "store_response_invalid"),
    (403, "worker", "store_response_invalid"),
    (403, "picture", "store_response_invalid"),
    (401, "read", "store_response_invalid"),
    (429, "read", "store_response_invalid"),
    (503, "read", "store_response_invalid"),
])
async def test_only_the_already_refused_read_can_report_a_merchant_denial(
    monkeypatch, caplog, status, mode, expected,
):
    requests = []
    host = "store.example"
    # The trailing slash can normally lead to a page lookup. A challenge must still stop here.
    path = "/products/test-item/" if mode == "challenge" else "/products/test-item"
    headers = {"CF-Mitigated": "challenge"} if mode == "challenge" else {"X-Shopify-API-Version": live._VERSION}

    def fake(request):
        requests.append(request)
        assert request.method == "POST"
        return httpx.Response(status, headers={**headers, "X-Note": "private-marker"},
                              json={"errors": [{"message": "private-marker"}]})

    monkeypatch.setattr(live, "_PinnedTransport", lambda *_: httpx.MockTransport(fake))
    monkeypatch.setattr(live.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(live.pinned_fetch, "refused_lb_ip_digests", lambda: set())
    monkeypatch.setattr(live, "_public_host", lambda *_, **kwargs: True)
    monkeypatch.setattr(budget, "spend", AsyncMock())
    monkeypatch.setattr(product_read, "_catalog", AsyncMock(return_value=None))
    monkeypatch.setattr(product_read.pages, "read_html", AsyncMock(side_effect=AssertionError("unexpected page read")))

    token = budget.enter("tester", product_read=mode not in ("prepare", "worker"), worker=mode == "worker")
    try:
        with pytest.raises(PurchaseRefused) as failure:
            if mode in ("read", "challenge"):
                await product_read._observe(host, "https://" + host + path, path, "123456", "US", "USD")
            else:
                listing = live._PICTURES_QUERY if mode == "picture" else live._OPTIONS_QUERY
                await live._fetch(live.PublicHost(host, True), None, "test-item", "US", listing=listing)
    finally:
        budget.leave(token)
    assert len(requests) == budget.spend.await_count == 1
    output = agent_commerce_reap._refused(failure.value)
    assert output.status_code == 409
    assert json.loads(output.body) == {"error": "row_variant_unverified", "verification_reason": expected}
    assert f"store_read source=shopify status={status} reason={expected}" in caplog.text
    assert "private-marker" not in caplog.text and host not in caplog.text
