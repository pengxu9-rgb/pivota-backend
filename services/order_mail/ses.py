"""Pull-only SES adapter. Trust boundary: dedicated private SQS queue with an explicit
deny for all sends except the two SES-only SNS topics. No HTTP notification endpoint.
"""
from __future__ import annotations

import asyncio
import json
import os
import re

from botocore.exceptions import ClientError

from .delivery import MAX_BYTES, Throttled, deliver_one, feedback, receive
from .store import Blocked, Vault, check, heartbeat, maintain


class Transport:
    def __init__(self, ses, configuration):
        self.client = ses
        self.configuration = configuration

    async def send(self, source, recipient, data):
        try:
            answer = await asyncio.to_thread(self.client.send_raw_email, Source=source,
                                             Destinations=[recipient], RawMessage={"Data": data},
                                             ConfigurationSetName=self.configuration)
            return answer["MessageId"]
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("Throttling", "ThrottlingException"):
                raise Throttled() from None
            raise Blocked("send_uncertain") from None


class Inbox:
    def __init__(self, queue, storage, *, url, inbound, reports, bucket, account):
        check(re.fullmatch(r"\d{12}", account) and inbound != reports, "mail_config")
        for arn in (inbound, reports):
            check(re.fullmatch(r"arn:aws:sns:[a-z0-9-]+:" + account + r":[a-zA-Z0-9_-]+", arn), "mail_config")
        check(re.fullmatch(r"https://sqs\.[a-z0-9-]+\.amazonaws\.com/" + account + r"/[a-zA-Z0-9_-]+", url),
              "mail_config")
        self.queue, self.storage, self.url = queue, storage, url
        self.inbound, self.reports, self.bucket, self.account = inbound, reports, bucket, account

    def _read(self, key):
        response = self.storage.get_object(Bucket=self.bucket, Key=key, ExpectedBucketOwner=self.account)
        stream = response["Body"]
        try:
            check(0 < response["ContentLength"] <= MAX_BYTES)
            raw = stream.read(MAX_BYTES + 1)
            check(len(raw) == response["ContentLength"])
            return raw
        finally:
            stream.close()

    async def _process(self, vault, body):
        envelope = json.loads(body)
        check(envelope["Type"] == "Notification")
        topic = envelope["TopicArn"]
        check(topic in (self.inbound, self.reports))
        data = json.loads(envelope["Message"])
        mail = data["mail"]
        key = mail["messageId"]
        check(re.fullmatch(r"[A-Za-z0-9-]{1,160}", key))
        if topic == self.reports:
            check(mail["sendingAccountId"] == self.account)
            return await feedback(data["eventType"], key)
        check(data["notificationType"] == "Received")
        receipt = data["receipt"]
        action = receipt["action"]
        check(action["type"] == "S3" and action["bucketName"] == self.bucket and action["objectKey"] == key)
        check(len(mail["destination"]) == 1 and receipt["recipients"] == mail["destination"])
        target = mail["destination"][0]
        check(re.fullmatch(r"(?:order|reply)-[a-z]{32}@" + re.escape(vault.domain), target))
        for verdict in ("spamVerdict", "virusVerdict", "dkimVerdict", "dmarcVerdict"):
            check(receipt[verdict]["status"] == "PASS")
        raw = await asyncio.to_thread(self._read, key)
        return await receive(vault, key, target, raw)

    async def poll(self, vault):
        answer = await asyncio.to_thread(self.queue.receive_message, QueueUrl=self.url,
                                         MaxNumberOfMessages=1, WaitTimeSeconds=1)
        messages = answer.get("Messages", [])
        if not messages:
            return "idle"
        item = messages[0]
        try:
            outcome = await self._process(vault, item["Body"])
        except Exception:
            # Never acknowledge before commit. Queue redrive quarantines poison mail.
            return "retained"
        await asyncio.to_thread(self.queue.delete_message, QueueUrl=self.url, ReceiptHandle=item["ReceiptHandle"])
        return outcome


async def tick():
    """Explicit, separately scheduled worker. No startup hook or automatic provider provisioning."""
    import boto3
    from botocore.config import Config

    vault = Vault.configured()
    env = os.environ
    check(env.get("ORDER_MAIL_QUEUE_POLICY_VERIFIED") == "1", "mail_config")
    config = Config(connect_timeout=4, read_timeout=15, retries={"total_max_attempts": 1})
    session = boto3.Session(region_name=env["ORDER_MAIL_REGION"])
    inbox = Inbox(session.client("sqs", config=config), session.client("s3", config=config),
                  url=env["ORDER_MAIL_QUEUE"], inbound=env["ORDER_MAIL_INBOUND_TOPIC"],
                  reports=env["ORDER_MAIL_REPORT_TOPIC"], bucket=env["ORDER_MAIL_BUCKET"],
                  account=env["ORDER_MAIL_ACCOUNT"])
    await maintain()
    received = await inbox.poll(vault)
    sent = "paused"
    if env.get("ORDER_MAIL_SEND_ENABLED") == "1":
        client = Transport(session.client("ses", config=config), env["ORDER_MAIL_CONFIG_SET"])
        sent = await deliver_one(vault, client)
        if received != "retained" and sent in ("accepted", "idle"):
            await heartbeat(vault)
    return {"received": received, "sent": sent}
