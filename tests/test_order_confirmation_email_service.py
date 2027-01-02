from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from utils.email_sender import EmailSendResult
from utils.order_track_token import verify_order_track_token


def _order(**overrides):
    base = {
        "order_id": "ORD_EMAIL_1",
        "merchant_id": "merch_email",
        "customer_name": "Buyer Example",
        "customer_email": "buyer@example.com",
        "items": [{"title": "Test Item", "quantity": 2}],
        "total": "45.20",
        "currency": "USD",
        "metadata": {},
        "created_at": datetime(2026, 5, 29, 12, 0, tzinfo=timezone.utc),
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_order_confirmation_email_once_skips_when_flag_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.order_confirmation_email_service as service

    send_calls: list[dict] = []

    async def fake_get_order(_order_id: str):
        raise AssertionError("flag-off send should not load the order")

    def fake_send_email(**kwargs):
        send_calls.append(kwargs)
        return EmailSendResult(ok=True, provider="test", message_id="msg_1")

    monkeypatch.delenv("ORDER_CONFIRMATION_EMAIL_ENABLED", raising=False)
    monkeypatch.setattr(service, "get_order", fake_get_order)
    monkeypatch.setattr(service, "send_email", fake_send_email)

    result = await service.send_order_confirmation_email_once("ORD_EMAIL_1")

    assert result.ok is False
    assert result.error == "DISABLED"
    assert send_calls == []


@pytest.mark.asyncio
async def test_order_confirmation_email_once_skips_when_already_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.order_confirmation_email_service as service

    send_calls: list[dict] = []

    async def fake_get_order(_order_id: str):
        return _order(metadata={"order_confirmation_email_sent_at": "2026-05-29T12:00:00+00:00"})

    def fake_send_email(**kwargs):
        send_calls.append(kwargs)
        return EmailSendResult(ok=True, provider="test", message_id="msg_1")

    monkeypatch.setenv("ORDER_CONFIRMATION_EMAIL_ENABLED", "true")
    monkeypatch.setattr(service, "get_order", fake_get_order)
    monkeypatch.setattr(service, "send_email", fake_send_email)

    result = await service.send_order_confirmation_email_once("ORD_EMAIL_1")

    assert result.ok is False
    assert result.error == "ALREADY_SENT"
    assert send_calls == []


@pytest.mark.asyncio
async def test_order_confirmation_email_once_sends_and_marks_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.order_confirmation_email_service as service

    send_calls: list[dict] = []
    updates: list[tuple[str, dict]] = []

    async def fake_get_order(_order_id: str):
        return _order()

    async def fake_get_primary_store(_merchant_id: str):
        return {
            "name": "Demo Store",
            "support_email": "support@example.com",
            "domain": "demo.example.com",
        }

    async def fake_update_order(order_id: str, update_data: dict) -> bool:
        updates.append((order_id, update_data))
        return True

    def fake_send_email(**kwargs):
        send_calls.append(kwargs)
        return EmailSendResult(ok=True, provider="test", message_id="msg_1")

    monkeypatch.setenv("ORDER_CONFIRMATION_EMAIL_ENABLED", "true")
    monkeypatch.setenv("ORDER_TRACK_TOKEN_SECRET", "test-order-track-secret")
    monkeypatch.setenv("CHECKOUT_UI_BASE_URL", "https://agent.pivota.cc")
    monkeypatch.setenv("FROM_EMAIL", "noreply@example.com")
    monkeypatch.setattr(service, "get_order", fake_get_order)
    monkeypatch.setattr(service, "get_primary_store", fake_get_primary_store)
    monkeypatch.setattr(service, "update_order", fake_update_order)
    monkeypatch.setattr(service, "send_email", fake_send_email)

    result = await service.send_order_confirmation_email_once("ORD_EMAIL_1")

    assert result.ok is True
    assert send_calls[0]["to_email"] == "buyer@example.com"
    assert send_calls[0]["subject"] == "Your Pivota order is confirmed"
    assert send_calls[0]["from_email"] == "noreply@example.com"
    assert send_calls[0]["reply_to"] == "support@example.com"
    assert "https://agent.pivota.cc/order/track?token=" in send_calls[0]["text_body"]

    parsed = urlparse(send_calls[0]["text_body"].split("Track your order: ", 1)[1].splitlines()[0])
    token = parse_qs(parsed.query)["token"][0]
    assert verify_order_track_token(token) == "ORD_EMAIL_1"

    assert updates[0][0] == "ORD_EMAIL_1"
    metadata = updates[0][1]["metadata"]
    assert metadata["order_confirmation_email_provider"] == "test"
    assert metadata["order_confirmation_email_message_id"] == "msg_1"
    assert metadata["order_confirmation_email_sent_at"]


@pytest.mark.asyncio
async def test_asserted_contact_never_receives_a_confirmation_or_tracking_token(monkeypatch):
    import services.order_confirmation_email_service as service

    order = _order(metadata={"buyer_identity_provenance": "agent_asserted"})

    async def load(_):
        return order

    def forbidden(*args, **kwargs):
        pytest.fail("unverified contact must not get mail or a tracking token")

    monkeypatch.setenv("ORDER_CONFIRMATION_EMAIL_ENABLED", "1")
    monkeypatch.setattr(service, "get_order", load)
    monkeypatch.setattr(service, "send_email", forbidden)
    monkeypatch.setattr(service, "mint_order_track_token", forbidden)
    assert (await service.send_order_confirmation_email(order)).error == "UNVERIFIED_RECIPIENT"
    assert (await service.send_order_confirmation_email_once(order["order_id"])).error == "UNVERIFIED_RECIPIENT"


@pytest.mark.asyncio
async def test_asserted_contact_gets_no_review_invitation_even_with_force(monkeypatch):
    from fastapi import HTTPException, Response
    from routes import reviews_invitation_issuer as issuer

    order = _order(metadata={"buyer_identity_provenance": "agent_asserted"}, payment_status="paid")

    async def load(_):
        return order

    monkeypatch.setattr(issuer, "get_order", load)
    monkeypatch.setattr(issuer, "_require_internal_key", lambda _: None)
    monkeypatch.setattr(issuer, "buyer_submit_enabled", lambda: True)
    monkeypatch.setattr(issuer, "buyer_submit_merchant_allowed", lambda _: True)
    monkeypatch.setattr(issuer, "_invitation_link_base_url", lambda: "https://example.com")
    req = issuer.SendInvitationEmailFromOrderRequest(
        merchant_id=order["merchant_id"], order_id=order["order_id"], force=True,
    )
    result = await issuer.send_invitation_email_from_order(req, Response())
    assert result["sent"] is False and result["reason"] == "UNVERIFIED_RECIPIENT"
    with pytest.raises(HTTPException) as error:
        await issuer.mint_invitations_from_paid_order(
            merchant_id=order["merchant_id"], order=order, ttl_seconds=300,
        )
    assert error.value.detail == "UNVERIFIED_RECIPIENT"
