"""Merchant notifications and thread-bound plain-text replies. No payment actions."""
from __future__ import annotations

import base64
import re
from email import policy
from email.message import EmailMessage
from email.parser import BytesHeaderParser, BytesParser

from db.database import database
from .store import Blocked, DAY, check, digest, now

MAX_BYTES = 2 * 1024 * 1024


def _headers(raw, target):
    check(0 < len(raw) <= MAX_BYTES)
    header, sep, _ = raw.replace(b"\r\n", b"\n").partition(b"\n\n")
    check(sep and len(header) <= 16384 and b"\0" not in header and b"\r" not in header)
    msg = BytesHeaderParser(policy=policy.strict).parsebytes(header + b"\n\n")
    for name in ("From", "To"):
        check(len(msg.get_all(name, [])) == 1 and not msg[name].defects and len(msg[name].addresses) == 1)
    check(msg["To"].addresses[0].addr_spec == target)
    check(not any(k.lower().startswith("resent-") for k in msg))
    check(not any(k in msg for k in ("Cc", "Bcc", "Auto-Submitted", "List-Id", "X-Loop", "Precedence")))
    check(msg.get_content_type() != "multipart/report" and msg.get("Return-Path") != "<>")
    check(len(msg.get_all("Message-ID", [])) == 1 and re.fullmatch(r"<[^<>\s]{3,240}>", str(msg["Message-ID"])))
    return msg


def _buyer_text(raw, msg, destination):
    # Only an explicit, unquoted plain-text reply. In particular never relay a quoted
    # receipt, buyer signature containing an email address, or the buyer's headers.
    check(len(raw) <= 16384 and msg.get_content_type() == "text/plain"
          and len(msg.get_all("Content-Type", [])) <= 1 and "Content-Disposition" not in msg)
    text = BytesParser(policy=policy.strict).parsebytes(raw).get_content().strip()
    check(text.startswith("SEND: ") and len(text) <= 2000 and "@" not in text
          and "\n" not in text and "\r" not in text and ">" not in text and destination not in text)
    check(text[6:].strip())
    return text[6:]


def _build(grant, alias, reply, text, domain):
    out = EmailMessage(policy=policy.SMTP)
    if reply:
        out["From"] = f"{grant.merchant} via Pivota <notifications@{domain}>"
        out["To"] = grant.destination
        out["Reply-To"] = reply
        out["Subject"] = f"New store message from {grant.merchant} via Pivota"
        out.set_content(
            f"Pivota received a message from {grant.merchant} for your order. "
            "The store is the seller. You chose private order notifications.\n\n"
            "For the original message or order lookup, contact your Pivota pilot support contact. "
            "If you did not request this service, report it there.\n\n"
            "To reply to store support, reply in plain text with one line beginning SEND: "
            "and remove the quoted message and signature. Never send codes, addresses or payment details."
        )
    else:
        out["From"] = f"Buyer via Pivota <{alias}>"
        out["To"] = grant.support
        out["Reply-To"] = alias
        out["Subject"] = "Buyer reply via Pivota"
        out.set_content(text)
    out["Auto-Submitted"] = "auto-generated"
    return base64.b64encode(out.as_bytes()).decode()


async def receive(vault, event_id, target, raw):
    """Called only after the trusted provider adapter screens the envelope and message."""
    try:
        headers = _headers(raw, target)
        sender = headers["From"].addresses[0].addr_spec
        original_id = str(headers["Message-ID"])
        buyer_reply = target.startswith("reply-")
        if buyer_reply:
            thread = await database.fetch_one("""
                SELECT route_key,provider_key FROM order_mail_queue WHERE reply_key=:key
                AND state IN ('accepted','delivered') AND expires>:at
            """, {"key": digest(target), "at": now()})
            check(thread and len(headers.get_all("In-Reply-To", [])) == 1)
            match = re.fullmatch(r"<([A-Za-z0-9-]+)@(?:[a-z0-9-]+\.)*amazonses\.com>",
                                 str(headers["In-Reply-To"]))
            check(match and thread["provider_key"] == digest(match[1]))
            grant, alias = await vault.route(thread["route_key"])
            check(sender == grant.destination)
            reply, text = None, _buyer_text(raw, headers, grant.destination)
        else:
            route = await database.fetch_one("SELECT route_key FROM order_mail_routes WHERE alias_key=:key",
                                             {"key": digest(target)})
            check(route)
            grant, alias = await vault.route(route["route_key"])
            check(sender == grant.sender and alias == target)
            reply, text = vault.address("reply"), None
    except Exception:
        raise Blocked("mail_refused") from None

    at = now()
    event = digest(target, event_id)
    identity = digest(target, original_id)
    fingerprint = digest(base64.b64encode(raw).decode())
    data = {"payload": _build(grant, alias, reply, text, vault.domain),
            "original": base64.b64encode(raw).decode() if reply else None}
    async with database.transaction():
        inserted = await database.fetch_one("""
            INSERT INTO order_mail_queue(event_key,route_key,message_key,fingerprint,reply_key,
                                         sealed,state,due,expires)
            VALUES (:event,:route,:identity,:fingerprint,:reply,:payload,'queued',:at,:expires)
            ON CONFLICT DO NOTHING RETURNING event_key
        """, {"event": event, "route": grant.key, "identity": identity, "fingerprint": fingerprint,
              "reply": digest(reply) if reply else None, "at": at, "expires": at + 30 * DAY,
              "payload": vault.seal("mail:" + grant.key + ":" + event, data)})
        if not inserted:
            old = await database.fetch_all("""
                SELECT message_key,fingerprint FROM order_mail_queue
                WHERE event_key=:event OR message_key=:identity
            """, {"event": event, "identity": identity})
            check(len(old) == 1 and old[0]["message_key"] == identity
                  and old[0]["fingerprint"] == fingerprint, "mail_conflict")
            return "duplicate"
    return "queued"


class Throttled(Exception):
    """A definite provider rejection before accepting mail."""


async def deliver_one(vault, transport):
    at = now()
    row = await database.fetch_one("""
        UPDATE order_mail_queue SET state='sending', attempts=attempts+1, due=:deadline
        WHERE event_key=(SELECT event_key FROM order_mail_queue
            WHERE state='queued' AND due<=:at AND expires>:at ORDER BY due,event_key LIMIT 1)
        AND state='queued' AND due<=:at RETURNING *
    """, {"at": at, "deadline": at + 300})
    if not row:
        return "idle"
    event, key = row["event_key"], row["route_key"]
    state, provider, due = "recovery", None, at
    try:
        grant, alias = await vault.route(key)
        data = vault.open("mail:" + key + ":" + event, row["sealed"])
        buyer = data["original"] is not None
        recipient = grant.destination if buyer else grant.support
        source = f"notifications@{vault.domain}" if buyer else alias
        result = await transport.send(source, recipient, base64.b64decode(data["payload"]))
        check(isinstance(result, str) and re.fullmatch(r"[a-zA-Z0-9-]{1,160}", result))
        state, provider, due = "accepted", digest(result), at + 3 * DAY
    except Throttled:
        if row["attempts"] < 3:
            state, due = "queued", at + 60 * row["attempts"]
    except Exception:
        # Includes ambiguous network failures. Don't leak provider diagnostics or resend.
        pass
    await database.execute("""
        UPDATE order_mail_queue SET state=:state,provider_key=:provider,due=:due
        WHERE event_key=:event AND state='sending'
    """, {"state": state, "provider": provider, "due": due, "event": event})
    return state


async def feedback(kind, message_id):
    state = {"Delivery": "delivered", "Bounce": "recovery", "Complaint": "complaint"}.get(kind)
    check(state and message_id)
    async with database.transaction():
        row = await database.fetch_one("""
            UPDATE order_mail_queue SET state=CASE
                WHEN state='complaint' THEN state
                WHEN state='recovery' AND :incoming='delivered' THEN state
                ELSE :state END
            WHERE provider_key=:provider RETURNING route_key
        """, {"incoming": state, "state": state, "provider": digest(message_id)})
        check(row, "unmatched_feedback")
        if state == "complaint":
            await database.execute("UPDATE order_mail_routes SET active=0 WHERE route_key=:key",
                                   {"key": row["route_key"]})
    return "recorded"
