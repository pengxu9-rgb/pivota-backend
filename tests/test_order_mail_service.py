"""Private fixtures only. No AWS client or network credentials required."""
import asyncio
import io
import json
from dataclasses import replace
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError

from db.database import database
from services.order_mail import delivery, store
from services.order_mail.ses import Inbox, Transport
from services.order_mail.store import Blocked, Grant, Vault, digest, now

DDL = Path(__file__).parents[1] / "db/migrations/337_order_mail.sql.disabled"
KEY = b"k" * 32
ACCOUNT = "000000000001"
INBOUND = f"arn:aws:sns:us-west-2:{ACCOUNT}:inbound"
REPORT = f"arn:aws:sns:us-west-2:{ACCOUNT}:report"
URL = f"https://sqs.us-west-2.amazonaws.com/{ACCOUNT}/mail"
SECRET = "private-link-and-token"
EVENT = "fixture1"


@pytest.fixture
async def maildb():
    from db.database import IS_POSTGRES
    if IS_POSTGRES:
        import os
        assert "_test" in os.environ["DATABASE_URL"] or "dialect_check" in os.environ["DATABASE_URL"]
    if not database.is_connected:
        await database.connect()
    for sql in DDL.read_text().split(";"):
        if sql.strip():
            await database.execute(sql)
    await database.execute("DELETE FROM order_mail_queue")
    await database.execute("DELETE FROM order_mail_routes")
    grant = Grant("purchase1", "agent1", "owner1", "shop.invalid", "buyer@example.invalid",
                  "orders@shop.invalid", "help@shop.invalid", "record1", "verified1", now())
    vault = Vault("relay.invalid", KEY)
    alias = await vault.allocate(grant)
    yield vault, grant, alias
    await database.disconnect()


def mime(sender, target, body=SECRET, parent=None):
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"], msg["To"] = sender, target
    msg["Subject"] = SECRET
    msg["Message-ID"] = "<msg1@shop.invalid>"
    msg["Reply-To"] = "eve@elsewhere.invalid"
    if parent:
        msg["In-Reply-To"] = f"<{parent}@us-west-2.amazonses.com>"
    msg.set_content(body)
    return msg.as_bytes()


def provider(target, raw, *, kind="Received", verdict="PASS", topic=INBOUND, destinations=None):
    queue, storage = Mock(), Mock()
    data = {"notificationType": kind, "eventType": kind,
            "mail": {"messageId": EVENT, "destination": destinations or [target], "sendingAccountId": ACCOUNT},
            "receipt": {"action": {"type": "S3", "bucketName": "bucket", "objectKey": EVENT},
                        "recipients": [target],
                        **{k + "Verdict": {"status": verdict} for k in ("spam", "virus", "dkim", "dmarc")}}}
    body = {"Type": "Notification", "TopicArn": topic, "Message": json.dumps(data)}
    queue.receive_message.return_value = {"Messages": [{"Body": json.dumps(body), "ReceiptHandle": "fixture"}]}
    storage.get_object.side_effect = lambda **kw: {"ContentLength": len(raw), "Body": io.BytesIO(raw)}
    return Inbox(queue, storage, url=URL, inbound=INBOUND, reports=REPORT, bucket="bucket", account=ACCOUNT)


async def test_restart_recovery_thread_and_complaint(maildb, caplog):
    vault, grant, alias = maildb
    assert alias == await vault.allocate(grant)
    raw = mime(grant.sender, alias)
    inbox = provider(alias, raw)
    assert await inbox.poll(vault) == "queued"
    assert await inbox.poll(vault) == "duplicate"
    assert inbox.queue.delete_message.call_count == 2
    with pytest.raises(Blocked):
        await delivery.receive(vault, EVENT, alias, raw + b"conflicting")
    with pytest.raises(Blocked):
        await vault.allocate(replace(grant, destination="changed@example.invalid"))
    row = await database.fetch_one("SELECT * FROM order_mail_queue")
    await database.disconnect()
    await database.connect()
    reopened = Vault("relay.invalid", KEY)
    assert await reopened.recover(grant, row["event_key"]) == (alias, raw)
    with pytest.raises(Blocked):
        await reopened.recover(replace(grant, owner="other"), row["event_key"])
    with pytest.raises(Blocked):
        await Vault("relay.invalid", b"x" * 32).route(grant.key)
    ses = Mock()
    ses.send_raw_email.return_value = {"MessageId": EVENT}
    assert await delivery.deliver_one(reopened, Transport(ses, "events")) == "accepted"
    args = ses.send_raw_email.call_args.kwargs
    assert args["Destinations"] == [grant.destination]
    payload = args["RawMessage"]["Data"]
    notice = BytesParser(policy=policy.default).parsebytes(payload)
    assert "shop.invalid via Pivota" in str(notice["From"])
    assert not notice.is_multipart()
    assert SECRET.encode() not in payload and alias.encode() not in payload
    reply = str(notice["Reply-To"])
    assert reply.startswith("reply-") and grant.destination not in reply
    assert await delivery.deliver_one(reopened, Transport(ses, "events")) == "idle"
    assert await provider(alias, raw, kind="Delivery", topic=REPORT).poll(reopened) == "recorded"
    assert await database.fetch_val("SELECT state FROM order_mail_queue") == "delivered"
    for sender, parent, body in ((grant.destination, "wrong", "SEND: exchange"),
                                 ("fake@test.invalid", EVENT, "SEND: exchange"),
                                 (grant.destination, EVENT, "SEND: buyer@example.invalid"),
                                 (grant.destination, EVENT, "SEND: ok\n> quoted")):
        with pytest.raises(Blocked):
            await delivery.receive(reopened, "reply", reply, mime(sender, reply, body, parent))
    response = mime(grant.destination, reply, "SEND: exchange", EVENT)
    assert await delivery.receive(reopened, "reply", reply, response) == "queued"
    ses.send_raw_email.return_value = {"MessageId": "other"}
    assert await delivery.deliver_one(reopened, Transport(ses, "events")) == "accepted"
    out = ses.send_raw_email.call_args.kwargs
    assert out["Source"] == alias and out["Destinations"] == [grant.support]
    reply_bytes = out["RawMessage"]["Data"]
    assert b"exchange" in reply_bytes and b"eve@" not in reply_bytes and grant.destination.encode() not in reply_bytes
    await delivery.feedback("Complaint", EVENT)
    with pytest.raises(Blocked):
        await reopened.route(grant.key)
    for needle in (SECRET, grant.destination, grant.support, alias, reply):
        assert needle not in str(dict(row)) + repr((grant, vault)) + caplog.text


@pytest.mark.parametrize("fault", ["verdict", "fake", "multiple", "wrong-topic", "spoof", "untrusted", "oversize"])
async def test_bad_input_retained_without_ack(maildb, fault):
    vault, grant, alias = maildb
    raw = mime("fake@shop.invalid" if fault == "fake" else grant.sender, alias)
    if fault == "spoof":
        raw = b"To: other@example.invalid\r\n" + raw
    if fault == "untrusted":
        raw = b"Authentication-Results: pass\r\n" + raw
    if fault == "oversize":
        raw += b"x" * delivery.MAX_BYTES
    inbox = provider(alias, raw, verdict="FAIL" if fault in ("untrusted", "verdict") else "PASS",
                     topic="untrusted" if fault == "wrong-topic" else INBOUND,
                     destinations=[alias, "another"] if fault == "multiple" else [alias])
    assert await inbox.poll(vault) == "retained"
    inbox.queue.delete_message.assert_not_called()
    assert not await database.fetch_val("SELECT count(*) FROM order_mail_queue")


async def test_concurrent_delivery_and_bounce(maildb):
    vault, grant, alias = maildb
    await delivery.receive(vault, EVENT, alias, mime(grant.sender, alias))
    sink = AsyncMock()
    sink.send.return_value = EVENT
    results = await asyncio.gather(*(delivery.deliver_one(vault, sink) for _ in range(3)))
    assert sorted(results) == ["accepted", "idle", "idle"]
    sink.send.assert_awaited_once()
    await delivery.feedback("Bounce", EVENT)
    await delivery.feedback("Delivery", EVENT)
    assert await database.fetch_val("SELECT state FROM order_mail_queue") == "recovery"


@pytest.mark.parametrize("error", ["throttled", "timeout", "crash", "retired"])
async def test_never_replay_uncertain_or_retired(maildb, error, caplog):
    vault, grant, alias = maildb
    await delivery.receive(vault, EVENT, alias, mime(grant.sender, alias))
    ses = Mock()
    ses.send_raw_email.side_effect = TimeoutError(SECRET)
    sender = Transport(ses, "events")
    if error == "throttled":
        ses.send_raw_email.side_effect = ClientError({"Error": {"Code": "Throttling"}}, "send")
        for _ in range(2):
            assert await delivery.deliver_one(vault, sender) == "queued"
            await database.execute("UPDATE order_mail_queue SET due=0")
    if error == "retired":
        await store.retire(grant.key)
    if error == "crash":
        await database.execute("UPDATE order_mail_queue SET state='sending',due=0")
        await store.maintain()
    else:
        assert await delivery.deliver_one(vault, sender) == "recovery"
    assert await delivery.deliver_one(vault, sender) == "idle"
    assert ses.send_raw_email.call_count == {"retired": 0, "crash": 0, "throttled": 3, "timeout": 1}[error]
    assert SECRET not in caplog.text
    await database.execute("UPDATE order_mail_queue SET expires=0")
    await database.execute("UPDATE order_mail_routes SET expires=0")
    await store.maintain()
    assert not await database.fetch_val("SELECT count(*) FROM order_mail_queue")
    assert not await database.fetch_val("SELECT count(*) FROM order_mail_routes")


async def test_worker_dark_by_default(monkeypatch):
    from jobs.order_mail import run
    monkeypatch.delenv("ORDER_MAIL_WORKER_ENABLED", raising=False)
    assert await run() == {"worker": "disabled"}


async def test_readiness_requires_same_domain_key_and_fresh_tick(maildb, monkeypatch):
    vault, _, _ = maildb
    await store.heartbeat(vault)
    await store.require_ready(vault)
    for other in (Vault("other.invalid", KEY), Vault(vault.domain, b"z" * 32)):
        with pytest.raises(Blocked):
            await store.require_ready(other)
    late = now() + 121
    monkeypatch.setattr(store, "now", lambda: late)
    with pytest.raises(Blocked):
        await store.require_ready(vault)
