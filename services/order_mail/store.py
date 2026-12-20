"""Encrypted routing and delivery records, independent of the checkout contact purge."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import string
import time
from dataclasses import asdict, dataclass

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from db.database import database

DAY = 86400
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


class Blocked(ValueError):
    """Only bounded, non-identifying errors escape the service."""


def check(ok, reason="mail_refused"):
    if not ok:
        raise Blocked(reason)


def now():
    return int(time.time())


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def mailbox(address):
    local, _, host = address.partition("@")
    check(len(address) <= 254 and HOST.fullmatch(host) and ".." not in local
          and not local.endswith(".") and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]{0,63}", local))
    return address


@dataclass(frozen=True, repr=False)
class Grant:
    purchase: str
    app: str
    owner: str
    merchant: str
    destination: str
    sender: str
    support: str
    consent_record: str
    verified_record: str
    consent_at: int
    version: str = "notice-v1"

    @property
    def key(self):
        return digest("purchase", self.purchase)


class Vault:
    def __init__(self, domain, key):
        check(HOST.fullmatch(domain) and len(domain) <= 150 and len(key) == 32, "mail_config")
        self.domain = domain
        self._cipher = AESGCM(key)

    @classmethod
    def configured(cls):
        try:
            return cls(os.environ["ORDER_MAIL_DOMAIN"],
                       base64.b64decode(os.environ["ORDER_MAIL_KEY"], validate=True))
        except Exception:
            raise Blocked("mail_config") from None

    def address(self, kind):
        local = "".join(secrets.choice(string.ascii_lowercase) for _ in range(32))
        return f"{kind}-{local}@{self.domain}"

    def seal(self, purpose, value):
        nonce = os.urandom(12)
        raw = self._cipher.encrypt(nonce, json.dumps(value).encode(), purpose.encode())
        return base64.b64encode(nonce + raw).decode()

    def open(self, purpose, value):
        try:
            raw = base64.b64decode(value, validate=True)
            return json.loads(self._cipher.decrypt(raw[:12], raw[12:], purpose.encode()))
        except Exception:
            raise Blocked("mail_unavailable") from None

    async def allocate(self, grant: Grant):
        """Internal only. The caller verifies explicit consent and mailbox ownership first."""
        check(all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", v)
                  for v in (grant.purchase, grant.app, grant.owner, grant.consent_record, grant.verified_record)))
        check(grant.version == "notice-v1" and 0 <= now() - grant.consent_at <= 1800)
        check(HOST.fullmatch(grant.merchant) and grant.merchant != self.domain)
        for address in (grant.destination, grant.sender, grant.support):
            check(not mailbox(address).endswith("@" + self.domain))
        check(grant.destination.lower() not in (grant.sender.lower(), grant.support.lower()))
        alias = self.address("order")
        await database.execute("""
            INSERT INTO order_mail_routes(route_key,alias_key,sealed,expires)
            VALUES (:key,:alias,:payload,:expires) ON CONFLICT(route_key) DO NOTHING
        """, {"key": grant.key, "alias": digest(alias), "expires": now() + 180 * DAY,
              "payload": self.seal("route:" + grant.key, [asdict(grant), alias])})
        previous, alias = await self.route(grant.key)
        check(previous == grant, "mail_conflict")
        return alias

    async def route(self, key):
        row = await database.fetch_one("""
            SELECT sealed,alias_key FROM order_mail_routes
            WHERE route_key=:key AND active=1 AND expires>:at
        """, {"key": key, "at": now()})
        check(row, "mail_unavailable")
        data, alias = self.open("route:" + key, row["sealed"])
        grant = Grant(**data)
        check(grant.key == key and digest(alias) == row["alias_key"] and alias.endswith("@" + self.domain))
        return grant, alias

    async def recover(self, grant, event):
        """Private adapter for a separately verified owner. No public route accepts these arguments."""
        stored, alias = await self.route(grant.key)
        check(grant == stored)
        row = await database.fetch_one("""
            SELECT sealed FROM order_mail_queue WHERE route_key=:route AND event_key=:event
            AND reply_key IS NOT NULL AND expires>:at
        """, {"event": event, "route": grant.key, "at": now()})
        check(row)
        data = self.open("mail:" + grant.key + ":" + event, row["sealed"])
        return alias, base64.b64decode(data["original"])


async def retire(key):
    await database.execute("UPDATE order_mail_routes SET active=0 WHERE route_key=:key", {"key": key})


async def maintain():
    at = now()
    async with database.transaction():
        # A worker crash after claiming might have happened AFTER submission. Never retry it.
        await database.execute("""
            UPDATE order_mail_queue SET state='recovery'
            WHERE state IN ('sending','accepted') AND due<=:at
        """, {"at": at})
        await database.execute("DELETE FROM order_mail_queue WHERE expires<=:at", {"at": at})
        await database.execute("""
            DELETE FROM order_mail_routes WHERE expires<=:at AND NOT EXISTS
            (SELECT 1 FROM order_mail_queue q WHERE q.route_key=order_mail_routes.route_key)
        """, {"at": at})


async def heartbeat(vault):
    # Domain and encryption-key continuity must hold across the worker and checkout.
    await database.execute("""
        INSERT INTO order_mail_health(service,sealed) VALUES ('relay',:sealed)
        ON CONFLICT(service) DO UPDATE SET sealed=excluded.sealed
    """, {"sealed": vault.seal("worker", [vault.domain, now()])})


async def require_ready(vault):
    value = await database.fetch_val("SELECT sealed FROM order_mail_health WHERE service='relay'")
    domain, timestamp = vault.open("worker", value)
    check(domain == vault.domain and 0 <= now() - timestamp <= 120, "mail_unavailable")
