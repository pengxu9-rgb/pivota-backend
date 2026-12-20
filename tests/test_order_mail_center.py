"""No live application, mail provider or real account. Attach only to this isolated test app."""
import base64
import json
import re
from email import policy
from email.message import EmailMessage
from pathlib import Path

import httpx
import pytest
from databases import Database
from fastapi import FastAPI

from routes import order_mail_center as ui
from services.order_mail import center, checkout, delivery, store
from utils import auth

DOMAIN = "shop.invalid"
HOST = "https://account.invalid"
CHOICE = dict(account="customer1", app="app1", owner="owner1", host="account.invalid")
RAW = "sensitive-synthetic-value"
URL = "https://shop.invalid/orders/private1234"
ROOT = Path(__file__).parents[1]


def message(body, subject="Your order is confirmed", html=False):
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = "orders@shop.invalid"
    msg["To"] = "alias@relay.invalid"
    msg["Message-ID"] = "<fixture@shop.invalid>"
    msg["Subject"] = subject
    msg.set_content(body, subtype="html" if html else "plain")
    return msg


def login(client, **overrides):
    data = dict(role="customer", scope="accounts", aud="accounts", amr="otp", auth_time=store.now(),
                customer_user_id="customer1", membership_type="customer", email="buyer@account.invalid")
    token = auth.create_access_token({**data, **overrides})
    client.cookies.set(ui.ACCESS_COOKIE_NAME, token)


def ticket(response, label):
    return re.search(r'value="([^"]+)">' + re.escape(label) + r"</button>", response.text)[1]


async def submit(client, page, label):
    return await client.post(ui.PATH, data={"ticket": ticket(page, label)})


@pytest.fixture
async def lab(monkeypatch, tmp_path):
    db = Database("sqlite+aiosqlite:///" + str(tmp_path / "private.sqlite"))
    for module in (center, store, delivery):
        monkeypatch.setattr(module, "database", db)
    monkeypatch.setattr(auth, "require_jwt_secret", lambda: "synthetic-unit-test-secret-for-account-cookie")
    monkeypatch.setenv("ORDER_MAIL_KEY", base64.b64encode(b"k" * 32).decode())
    monkeypatch.setenv("ORDER_MAIL_DOMAIN", "relay.invalid")
    monkeypatch.setenv("ORDER_MAIL_CENTER_ENABLED", "1")
    monkeypatch.setenv("ORDER_MAIL_CENTER_PILOT", json.dumps(CHOICE))
    async with db:
        for sql in (ROOT / "db/migrations/337_order_mail.sql.disabled").read_text().split(";"):
            if sql.strip():
                await db.execute(sql)
        for sql in (
            "CREATE TABLE shop_users (id,email_normalized,is_guest,primary_role)",
            "INSERT INTO shop_users VALUES ('customer1','buyer@account.invalid',0,'customer')",
            "CREATE TABLE buyer_identity_links (buyer_id,agent_id,agent_user_ref_hash,created_at)",
            "INSERT INTO buyer_identity_links VALUES ('customer1','app1','owner1','2025-01-01')",
            "CREATE TABLE agent_purchases (rail,rail_purchase_id,agent_id,agent_user_ref_hash)",
            "INSERT INTO agent_purchases VALUES ('a2a','purchase1','app1','owner1')",
            "CREATE TABLE buyer_audit_logs (buyer_id,agent_id,action,details)",
            """CREATE TABLE a2a_rail_purchases (id,agent_id,agent_user_ref_hash,state,merchant_domain,
                agenpaz_seller_id,product_key,checkout_url,currency,quantity,our_price_minor,created_at,
                merchant_order_status_url,order_mail_choice)""",
        ):
            await db.execute(sql)
        grant = store.Grant("purchase1", "app1", "owner1", DOMAIN, "buyer@account.invalid",
                            "orders@shop.invalid", "help@shop.invalid", "ref1", "ref2", store.now())
        vault = store.Vault.configured()
        alias = await vault.allocate(grant)
        row = dict(agenpaz_seller_id="seller", product_key="item", checkout_url="https://shop.invalid/cart",
                   currency="USD", quantity=1, our_price_minor=100)
        await db.execute("""INSERT INTO a2a_rail_purchases VALUES
            ('purchase1','app1','owner1','completed','shop.invalid','seller','item',
             'https://shop.invalid/cart','USD',1,100,'2026-10-10 10:00:00',:url,:choice)""",
                         {"url": URL, "choice": checkout._marker(row, grant, alias)})
        msg = message("Order number: #100001")
        msg.replace_header("To", alias)
        msg["X-Secret"] = RAW
        await delivery.receive(vault, "first", alias, msg.as_bytes())
        app = FastAPI()
        app.include_router(ui.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=HOST,
                                      headers={"Origin": HOST, "Sec-Fetch-Site": "same-origin"}) as client:
            login(client)
            yield client, db, alias


async def test_unmounted_disabled_and_private(lab, monkeypatch):
    client, db, alias = lab
    assert "order_mail_center" not in (ROOT / "main.py").read_text()
    assert ui.PATH not in (await client.get("/openapi.json")).text
    monkeypatch.delenv("ORDER_MAIL_CENTER_ENABLED")
    result = await client.get(ui.PATH)
    assert result.status_code == 404 and DOMAIN not in result.text
    assert not await db.fetch_val("SELECT count(*) FROM buyer_audit_logs")


async def test_explicit_reads_only_and_no_raw_content(lab, caplog):
    client, db, alias = lab
    inbox = await client.get(ui.PATH)
    assert inbox.status_code == 200 and DOMAIN in inbox.text and URL not in inbox.text
    order = await submit(client, inbox, "View messages")
    assert URL in order.text and "#100001" not in order.text
    read = await submit(client, order, "Review details")
    assert "#100001" in read.text and URL not in read.text
    for page in (inbox, order, read):
        assert "no-store" in page.headers["cache-control"]
        assert "default-src 'none'" in page.headers["content-security-policy"]
        for value in (RAW, alias, "buyer@account.invalid", "purchase1", "owner1", "orders@shop.invalid"):
            assert value not in page.text and value not in caplog.text
    reveal = await submit(client, order, "Show order address")
    assert alias in reveal.text
    assert await db.fetch_val("SELECT count(*) FROM buyer_audit_logs") == 3


@pytest.mark.parametrize("bad", [
    {"amr": "password"}, {"role": "admin"}, {"scope": "accounts_refresh"}, {"auth_time": 0},
    {"aud": "agent"}, {"membership_type": "merchant"}, {"customer_user_id": "different"},
])
async def test_agent_or_weak_session_is_refused(lab, bad):
    client, _, _ = lab
    login(client, **bad)
    assert (await client.get(ui.PATH)).status_code == 404


@pytest.mark.parametrize("sql", [
    "UPDATE buyer_identity_links SET buyer_id='other'",
    "UPDATE buyer_identity_links SET created_at='2027-01-01'",
    "UPDATE agent_purchases SET agent_id='another'",
    "UPDATE a2a_rail_purchases SET agent_user_ref_hash='other'",
    "UPDATE a2a_rail_purchases SET order_mail_choice='wrong'",
    "UPDATE a2a_rail_purchases SET state='paying'",
    "UPDATE shop_users SET is_guest=1",
    "UPDATE shop_users SET email_normalized='other@account.invalid'",
    "UPDATE order_mail_routes SET active=0",
    "UPDATE order_mail_routes SET expires=0",
])
async def test_recheck_after_owner_or_order_changes(lab, sql):
    client, db, alias = lab
    inbox = await client.get(ui.PATH)
    order = await submit(client, inbox, "View messages")
    await db.execute(sql)
    assert DOMAIN not in (await client.get(ui.PATH)).text
    assert (await submit(client, order, "Review details")).status_code == 404
    assert alias not in (await submit(client, order, "Show order address")).text


async def test_forged_actions_and_wrong_origin_refused(lab):
    client, db, _ = lab
    order = await submit(client, await client.get(ui.PATH), "View messages")
    manage = await submit(client, order, "Manage notices")
    data = {"ticket": ticket(manage, "Stop notices")}
    for headers in ({"Origin": "https://elsewhere.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
        assert (await client.post(ui.PATH, data=data, headers=headers)).status_code == 404
    assert (await client.post(ui.PATH, data={"ticket": "forged"})).status_code == 404
    login(client, auth_time=store.now() - 30)
    assert (await client.post(ui.PATH, data=data)).status_code == 404
    assert await db.fetch_val("SELECT active FROM order_mail_routes") == 1


async def test_stop_and_request_deletion_private_and_idempotent(lab):
    client, db, alias = lab
    order = await submit(client, await client.get(ui.PATH), "View messages")
    manage = await submit(client, order, "Manage notices")
    outcome = await submit(client, manage, "Stop and request deletion")
    assert "recorded for review" in outcome.text
    assert (await submit(client, manage, "Stop and request deletion")).status_code == 404
    assert (await submit(client, order, "Show order address")).status_code == 404
    assert await db.fetch_val("SELECT state FROM order_mail_queue") == "recovery"
    assert await db.fetch_val("SELECT state FROM a2a_rail_purchases") == "completed"
    assert await db.fetch_val("SELECT count(*) FROM buyer_audit_logs WHERE action='order_mail_stop_and_request_deletion'") == 1
    assert alias not in str(await db.fetch_val("SELECT details FROM buyer_audit_logs LIMIT 1"))


async def test_no_untrusted_links_and_no_private_reads_without_audit(lab):
    client, db, _ = lab
    await db.execute("UPDATE a2a_rail_purchases SET merchant_order_status_url='https://shop.invalid.evil.invalid/orders/token0001'")
    order = await submit(client, await client.get(ui.PATH), "View messages")
    assert "View at store" not in order.text
    await db.execute("DROP TABLE buyer_audit_logs")
    assert (await submit(client, order, "Review details")).status_code == 404


@pytest.mark.parametrize("body,subject,html", [
    ("Order number: #100001", "Your login code", False),
    ("Order number: #100001\nAccess code: 111111", "Your order is confirmed", False),
    ("Order number: #100001\nOrder number: #100002", "Your order is confirmed", False),
    ("<img src=https://evil.invalid>", "Your shipment update", True),
    ("Tracking number: TEST00000001\nhttps://evil.invalid", "Your shipment update", False),
    ("Order number: #100001", "Your order is confirmed", True),
])
def test_unsafe_or_unknown_content_hidden(body, subject, html):
    assert not center.safe_fields(message(body, subject, html).as_bytes())


def test_shipment_summary_and_attachments():
    msg = message("Shipment status: Label created\nTracking number: TEST00000001", "Your shipment update")
    assert dict(center.safe_fields(msg.as_bytes()))["Shipment status"] == "Label created"
    msg.add_attachment(b"never read", maintype="application", subtype="octet-stream", filename="file.txt")
    assert not center.safe_fields(msg.as_bytes())
