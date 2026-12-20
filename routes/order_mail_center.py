"""Unmounted pilot. No application imports or registers this router.

Even a future mount must opt in independently of the mail worker. No agent route,
email lookup, user-provided destination or public purchase identifier.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from html import escape
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from routes.accounts_orders_api import ACCESS_COOKIE_NAME, get_accounts_principal
from services.order_mail import center
from services.order_mail.store import HOST, Vault, check, digest, now
from utils.auth import decode_token

router = APIRouter(include_in_schema=False)
PATH = "/accounts/order-messages"
HEADERS = {
    "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; style-src 'unsafe-inline'",
    "X-Robots-Tag": "noindex, nofollow",
}
STYLE = """
*{box-sizing:border-box}body{background:#f5f6f8;color:#162a37;margin:0;font:16px/1.55 system-ui}
main{max-width:730px;margin:auto;padding:44px 20px}header{color:#096151;font-weight:750}
h1{font-size:clamp(1.8rem,6vw,2.4rem);letter-spacing:-.035em;line-height:1.2;margin-bottom:10px}
h2{font-size:1.15rem;margin:0}p{color:#495e69;margin:8px 0 16px}
article{background:white;border:1px solid #dce2e5;border-radius:16px;padding:22px;margin:18px 0;overflow-wrap:anywhere}
form{display:inline}button,a{font:inherit;font-weight:600;color:#096151}
button{background:#e7f4f0;border:0;border-radius:9px;padding:10px 14px;margin:5px 6px 5px 0;cursor:pointer}
button:focus-visible,a:focus-visible{outline:3px solid #206eba}
.danger{color:#97371b;background:#fff1eb}dt{color:#495e69}dd{font-weight:bold;margin:0 0 12px}
small{color:#52626b}a{display:inline-block;margin:10px 12px 10px 0}
"""


def page(title, body, code=200):
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)} · Pivota</title>
<style>{STYLE}</style></head><body><main><header>Pivota · Private order messages</header>
<h1>{escape(title)}</h1>{body}</main></body></html>""", status_code=code, headers=HEADERS)


async def _identity(request):
    check(os.getenv("ORDER_MAIL_CENTER_ENABLED") == "1")
    config = json.loads(os.environ["ORDER_MAIL_CENTER_PILOT"])
    host = config["host"]
    check(HOST.fullmatch(host) and request.headers.get("host") == host and request.url.scheme == "https")
    check(not request.query_params and request.headers.get("sec-fetch-site") in ("same-origin", "none"))
    if request.method == "POST":
        check(request.headers.get("origin") == "https://" + host
              and request.headers.get("sec-fetch-site") == "same-origin")
    token = request.cookies.get(ACCESS_COOKIE_NAME)
    check(token and len(token) <= 8192)
    claims = decode_token(token)
    check(claims.get("scope") == claims.get("aud") == "accounts" and claims.get("membership_type") == "customer"
          and claims.get("role") == "customer" and claims.get("customer_user_id") == config["account"]
          and type(claims.get("exp")) is int and claims["exp"] > now())
    user = await get_accounts_principal(request)
    check(user.amr == "otp" and user.auth_time and 0 <= now() - user.auth_time <= 300)
    return center.Owner(user.user_id, user.email_normalized, config["app"], config["owner"]), digest(token)


def _button(vault, session, order, action, label, event=""):
    payload = vault.seal("center:" + session, [order.key, action, event, now()])
    kind = ' class="danger"' if action.startswith("stop") else ""
    return (f'<form method="post" action="{PATH}"><button{kind} type="submit" name="ticket" '
            f'value="{escape(payload)}">{escape(label)}</button></form>')


async def _ticket(request, vault, session):
    check(request.headers.get("content-type") == "application/x-www-form-urlencoded")
    size = int(request.headers.get("content-length", "0"))
    check(0 < size < 2048)
    raw = bytearray()
    async for part in request.stream():
        check(len(raw) + len(part) <= size)
        raw.extend(part)
    check(len(raw) == size)
    form = parse_qs(raw.decode("ascii"), strict_parsing=True, max_num_fields=1)
    key, action, event, issued = vault.open("center:" + session, form["ticket"][0])
    check(0 <= now() - issued <= 300)
    return key, action, event


async def _render(request):
    owner, session = await _identity(request)
    vault = Vault.configured()
    orders = await center.orders(vault, owner)
    if request.method == "GET":
        intro = "<p>Open an order to review private notices from the store.</p>"
        cards = "".join(f'<article><h2>{escape(o.merchant)}</h2><p>Placed {escape(o.placed)} UTC</p>'
                        + _button(vault, session, o, "open", "View messages") + "</article>" for o in orders)
        return page("Your orders", intro + (cards or "<article>No active order messages.</article>"))
    key, action, event = await _ticket(request, vault, session)
    order = next(o for o in orders if o.key == key)
    value = await center.inspect(vault, owner, order, action, event)

    def button(name, label, message=""):
        return _button(vault, session, order, name, label, message)

    back = f'<a href="{PATH}">All orders</a>'
    if action == "open":
        body = back
        if order.store_link:
            body += f'<a href="{escape(order.store_link)}" target="_blank" rel="noreferrer noopener">View at store ↗</a>'
        items = await center.messages(order)
        for ref, at in items:
            stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%b %d, %Y · %H:%M UTC")
            body += f'<article><h2>Store message</h2><p>{stamp}</p>' + button("read", "Review details", ref) + "</article>"
        if not items:
            body += "<article>No recent messages from this store.</article>"
        body += '<article><h2>Order privacy</h2><p>Only reveal your order address for support or returns.</p>'
        body += button("contact", "Show order address") + button("manage", "Manage notices") + "</article>"
    elif action == "read":
        body = button("open", "Back to messages") + "<article><h2>Reported by the store</h2>"
        if value:
            body += "<dl>" + "".join(f"<dt>{escape(k)}</dt><dd>{escape(v)}</dd>" for k, v in value) + "</dl>"
        else:
            body += "<p>This message needs private review. Contact pilot support to recover it.</p>"
        body += "<small>Original email content, attachments and links are hidden.</small></article>"
    elif action == "contact":
        body = button("open", "Back to messages") + f"<article><h2>Private order address</h2><p>{escape(value)}</p>Use only with this store. Keep it out of chats and public posts.</article>"
    elif action == "manage":
        body = button("open", "Keep notices") + """<article><h2>Stop messages for this order?</h2>
        <p>This will close your private address and remove access to these messages. Change your
        contact with the store first so you can receive updates. A message already sending may still arrive.</p>
        <p>A deletion request goes to pilot support for review. It does not erase data immediately.</p>"""
        body += button("stop", "Stop notices") + button("stop_and_request_deletion", "Stop and request deletion") + "</article>"
    else:
        check(action in ("stop", "stop_and_request_deletion"))
        body = back + "<article>Notices stopped."
        if action == "stop_and_request_deletion":
            body += " Your deletion request was recorded for review."
        body += "</article>"
    return page(order.merchant, body)


@router.get(PATH, response_class=HTMLResponse)
@router.post(PATH, response_class=HTMLResponse)
async def messages_page(request: Request):
    try:
        return await _render(request)
    except Exception:
        return page("Unavailable", "<p>Sign in again or contact pilot support.</p>", 404)
