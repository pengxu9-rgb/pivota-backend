"""Single-process synthetic mail lab. All envelopes are injected by the test adapter.

Raw message headers cannot supply provider verdicts, destination ownership or consent.
Keep the merchant MIME intact inside a fresh wrapper. Never forward buyer headers.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesHeaderParser

DOMAIN = "relay.invalid"
MAX_BYTES = 256 * 1024
MAX_ATTEMPTS = 3
ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
MAILBOX = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}@[a-z0-9][a-z0-9-]{0,61}\.invalid")


class Refused(ValueError):
    """Only fixed reason codes leave the lab."""


def require(condition, reason="invalid_mail"):
    if not condition:
        raise Refused(reason)


@dataclass(frozen=True, repr=False)
class Binding:
    purchase: str
    buyer: str
    app: str
    merchant: str
    destination: str
    merchant_sender: str
    support: str


@dataclass(frozen=True, repr=False)
class Envelope:
    event: str
    recipient: str
    sender: str
    authenticated: bool
    clean: bool


@dataclass(frozen=True, repr=False)
class Incoming:
    binding: Binding
    event: str
    raw: bytes


@dataclass(frozen=True, repr=False)
class Delivery:
    recipient: str
    payload: bytes
    message_id: str
    reply_address: str | None


@dataclass(repr=False)
class Job:
    delivery: Delivery
    state: str = "queued"
    attempts: int = 0

    def attempt(self, result: str):
        """Simulate a local sink. Retry only an explicitly temporary rejection."""
        require(self.state == "queued", "delivery_closed")
        require(result in ("accepted", "temporary", "bounce", "uncertain"), "invalid_outcome")
        self.attempts += 1
        if result == "accepted":
            self.state = "delivered"
        elif result != "temporary" or self.attempts == MAX_ATTEMPTS:
            self.state = "recovery"


def _token() -> str:
    return secrets.token_hex(16)


def _headers(raw: bytes, env: Envelope):
    require(type(raw) is bytes and 0 < len(raw) <= MAX_BYTES)
    head, sep, body = raw.replace(b"\r\n", b"\n").partition(b"\n\n")
    require(sep and len(head) <= 8192 and b"\r" not in head and b"\0" not in raw)
    try:
        msg = BytesHeaderParser(policy=policy.strict).parsebytes(head + b"\n\n")
        for field, expected in (("From", env.sender), ("To", env.recipient)):
            require(len(msg.get_all(field, [])) == 1)
            value = msg[field]
            require(not value.defects and len(value.addresses) == 1)
            require(value.addresses[0].addr_spec == expected)
        require(not any(name.lower().startswith("resent-") for name in msg))
        require(not any(k in msg for k in ("Cc", "Bcc", "Auto-Submitted", "X-Loop",
                                           "Return-Path", "List-Id", "Precedence")))
        require(msg.get_content_type() != "multipart/report")
        require(len(msg.get_all("Message-ID", [])) == 1)
        require(re.fullmatch(r"<[A-Za-z0-9_.-]{1,80}@[a-z0-9-]{1,63}\.invalid>", str(msg["Message-ID"])))
        return msg, body
    except Exception:
        raise Refused("invalid_mail") from None


def _wrapper(sender, destination, subject, original_id):
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = sender
    message["To"] = destination
    message["Subject"] = subject
    message["Message-ID"] = f"<{_token()}@{DOMAIN}>"
    message["In-Reply-To"] = original_id
    message["Auto-Submitted"] = "auto-generated"
    return message


class Relay:
    """In-memory, single-writer test adapter. No generic send or live mailbox API."""

    def __init__(self):
        self.accept_new = True
        self._aliases = {}
        self._bindings = {}
        self._threads = {}
        self._seen = {}
        self._messages = {}
        self._pending = {}
        self._disabled = set()
        self._retired = set()
        self._outbox = {}

    def outbox(self, binding: Binding) -> tuple[Job, ...]:
        return tuple(self._outbox.get(binding, ()))

    def retire(self, binding: Binding):
        require(binding in self._outbox, "unknown_route")
        self._retired.add(binding)
        self.disable_extraction(binding)
        for job in self.outbox(binding):
            if job.state == "queued":
                job.state = "recovery"

    def allocate(self, binding: Binding, *, consent: bool, verified: bool, extract: bool) -> str:
        require(consent is True and verified is True and type(extract) is bool, "unapproved")
        for item in (binding.purchase, binding.app, binding.buyer, binding.merchant):
            require(type(item) is str and ID.fullmatch(item), "invalid_binding")
        for address in (binding.destination, binding.merchant_sender, binding.support):
            require(type(address) is str and MAILBOX.fullmatch(address)
                    and not address.endswith("@" + DOMAIN), "invalid_mailbox")
        require(binding.merchant_sender.endswith("@" + binding.merchant + ".invalid")
                and binding.support.endswith("@" + binding.merchant + ".invalid")
                and not binding.destination.endswith("@" + binding.merchant + ".invalid"), "identity_overlap")
        alias = self._aliases.get(binding.purchase)
        if alias:
            require(self._bindings[alias] == binding, "binding_conflict")
            require(binding not in self._retired, "retired")
            require(extract == (binding not in self._disabled), "consent_conflict")
            return alias
        require(self.accept_new, "allocation_paused")
        alias = f"order-{_token()}@{DOMAIN}"
        require(alias not in self._bindings, "address_collision")
        self._aliases[binding.purchase] = alias
        self._bindings[alias] = binding
        self._outbox[binding] = []
        if not extract:
            self._disabled.add(binding)
        return alias

    def disable_extraction(self, binding: Binding):
        self._disabled.add(binding)
        self._pending.pop(binding, None)

    def pending(self, binding: Binding) -> tuple[Incoming, ...]:
        return tuple(self._pending.get(binding, {}).values())

    def acknowledge(self, item: Incoming):
        queue = self._pending.get(item.binding, {})
        require(queue.get(item.event) == item, "unknown_event")
        del queue[item.event]

    def receive(self, env: Envelope, raw: bytes) -> Job:
        require(env.authenticated is True and env.clean is True, "untrusted")
        require(type(env.event) is str and ID.fullmatch(env.event))
        require(type(env.recipient) is str and type(env.sender) is str)
        thread = self._threads.get(env.recipient)
        if thread:
            binding, original_id, forward = thread
            require(forward.state == "delivered" and env.sender == binding.destination, "wrong_thread")
        else:
            binding = self._bindings.get(env.recipient)
            require(binding and env.sender == binding.merchant_sender, "unknown_route")
        require(binding not in self._retired, "retired")
        headers, body = _headers(raw, env)
        msg_id = str(headers["Message-ID"])
        event_key = (env.recipient, env.event)
        message_key = (env.recipient, msg_id)
        fingerprint = hashlib.sha256(raw).digest()
        for index, key in ((self._seen, event_key), (self._messages, message_key)):
            if key in index:
                previous, job = index[key]
                require(previous == fingerprint, "conflicting_replay")
                self._seen[event_key] = (previous, job)
                return job

        if thread:
            require(headers.get_all("In-Reply-To") == [forward.delivery.message_id], "wrong_thread")
            require(headers.get_content_type() == "text/plain"
                    and headers.get("Content-Transfer-Encoding", "7bit") in ("7bit", "8bit")
                    and "Content-Disposition" not in headers and body.isascii(), "unsupported_reply")
            message = _wrapper(self._aliases[binding.purchase], binding.support,
                               "Re: Store message", original_id)
            message.set_content(body.decode("ascii"))
            reply = None
        else:
            reply = f"reply-{_token()}@{DOMAIN}"
            require(reply not in self._threads, "address_collision")
            message = _wrapper(f"orders@{DOMAIN}", binding.destination, "Store message", msg_id)
            message["Reply-To"] = reply
            message.set_content("The original merchant message is attached. Reply to contact the store.")
            message.add_attachment(raw, maintype="application", subtype="octet-stream", filename="store.eml")

        job = Job(Delivery(str(message["To"]), message.as_bytes(), str(message["Message-ID"]), reply))
        self._outbox[binding].append(job)
        self._seen[event_key] = self._messages[message_key] = (fingerprint, job)
        if reply:
            self._threads[reply] = (binding, msg_id, job)
            if binding not in self._disabled:
                self._pending.setdefault(binding, {})[env.event] = Incoming(binding, env.event, raw)
        return job
