"""db/store_support_contacts.py -- the customer service contact each store publishes, for a buyer who has placed an
order there (migration 343, hand-applied).

ONE ROW PER STORE HOST (`fold`: lower case, one leading www. dropped, as `_merchant_domain_key` names a merchant). It
is written only by jobs/store_support_contact_refresh.py, from the store's own public pages, and read only by
`contact_for`. No order, buyer or purchase is named here.

ONLY WHAT AN AGENT MAY GIVE OUT IS STORED. `Contact.email` is an address on the store's own, its brand's or a help desk's
domain, in a support or general mailbox (the job chooses it; migration 343's CHECKs refuse any other kind). A free
mailbox, a name that may be a person's and an address on an unrelated domain are never written: such a store gets
its contact page alone.

A READ IS WHOLE OR IT CHANGES NOTHING IT FOUND BEFORE.
  * `save_read`, after a read that says what the store publishes now, replaces the contact: an address the pages no
    longer show is gone at once.
  * `save_try`, after a read the store refused or broke off, records only that we tried. The contact found before
    stays until it is too old to serve.

TOO OLD IS DECIDED AT READ TIME. `contact_for` gives nothing last seen more than `SERVE_DAYS` ago. No job deletes a row to
expire it, and an expired row is as if absent.

`withheld_at` IS A PERSON'S. Set by hand on a contact that proved wrong (docs/runbooks/store_support_contacts.md).
Nothing is served while it is set, and neither writer touches it.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, NamedTuple, Optional
from urllib.parse import urlsplit

from db.database import IS_POSTGRES, database

TABLE = "store_support_contacts"
#: A contact not seen on the store's pages for this long is not given out.
SERVE_DAYS = 30
#: The outcome of a try that did not finish; every other outcome belongs to a whole read.
UNREAD = "unread"

EMAIL_DOMAINS = frozenset({"own", "brand", "helpdesk"})
EMAIL_ROLES = frozenset({"support", "general"})
MAX_EMAIL_CHARS = 254
MAX_URL_CHARS = 320


@dataclass(frozen=True)
class Contact:
    """What one whole read found. All four email fields, or none."""

    email: Optional[str] = None
    email_domain: Optional[str] = None  # own | brand | helpdesk
    email_role: Optional[str] = None    # support | general
    email_page: Optional[str] = None    # which page showed it
    page_url: Optional[str] = None      # a contact page a buyer can open


class Tried(NamedTuple):
    outcome: str
    age_seconds: float  # since the last try, whole or not


def fold(host: Any) -> str:
    return str(host or "").strip().lower().removeprefix("www.")


def _age(column: str) -> str:
    if IS_POSTGRES:
        return f"CAST(EXTRACT(EPOCH FROM (now() - {column})) AS DOUBLE PRECISION)"
    return f"((julianday('now') - julianday({column})) * 86400.0)"


_SAVE_READ = """
    INSERT INTO store_support_contacts (store_host, email, email_domain, email_role, email_page, page_url, checked_at,
                                        tried_at, outcome)
    VALUES (:host, :email, :email_domain, :email_role, :email_page, :page_url, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
            :outcome)
    ON CONFLICT (store_host) DO UPDATE
       SET email = EXCLUDED.email, email_domain = EXCLUDED.email_domain, email_role = EXCLUDED.email_role,
           email_page = EXCLUDED.email_page, page_url = EXCLUDED.page_url, checked_at = EXCLUDED.checked_at,
           tried_at = EXCLUDED.tried_at, outcome = EXCLUDED.outcome
"""
_SAVE_TRY = """
    INSERT INTO store_support_contacts (store_host, tried_at, outcome)
    VALUES (:host, CURRENT_TIMESTAMP, :outcome)
    ON CONFLICT (store_host) DO UPDATE SET tried_at = EXCLUDED.tried_at, outcome = EXCLUDED.outcome
"""
_TRIED = f"SELECT store_host, outcome, {_age('tried_at')} AS age_seconds FROM store_support_contacts"
_CONTACT = f"""
    SELECT email, page_url, checked_at FROM store_support_contacts
     WHERE store_host = :host AND withheld_at IS NULL AND checked_at IS NOT NULL
       AND {_age('checked_at')} <= {SERVE_DAYS * 86400}.0
"""


async def save_read(host: str, contact: Contact, *, outcome: str) -> None:
    """A whole read: what it found replaces what was there. Raises on a database error, and on a contact of a kind that is
    never given out."""
    kinds = (contact.email_domain, contact.email_role, contact.email_page)
    if contact.email is None:
        usable = kinds == (None, None, None)
    else:
        usable = (len(contact.email) <= MAX_EMAIL_CHARS and contact.email_domain in EMAIL_DOMAINS
                  and contact.email_role in EMAIL_ROLES and bool(contact.email_page))
    if not usable or outcome == UNREAD or not (contact.page_url is None or _page_of(host, contact.page_url)):
        raise ValueError("not a contact that may be given out")
    await database.execute(_SAVE_READ, {
        "host": fold(host), "email": contact.email, "email_domain": contact.email_domain, "outcome": outcome,
        "email_role": contact.email_role, "email_page": contact.email_page, "page_url": contact.page_url})


async def save_try(host: str) -> None:
    """A read the store refused or broke off: what was found before stays as it is. Raises on a database error."""
    await database.execute(_SAVE_TRY, {"host": fold(host), "outcome": UNREAD})


async def tried() -> Dict[str, Tried]:
    """Every store ever tried, by folded host. Raises on a database error, a missing table included."""
    return {row["store_host"]: Tried(row["outcome"], float(row["age_seconds"]))
            for row in await database.fetch_all(_TRIED)}


def _page_of(host: str, url: Any) -> bool:
    """An https page of this store itself (its www or apex spelling), and nothing in the address but host and path."""
    try:
        parts = urlsplit(str(url or ""))
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and port is None and parts.netloc == parts.hostname and len(str(url)) <= MAX_URL_CHARS
            and fold(parts.hostname) == fold(host) and not parts.query and not parts.fragment)


def _utc(value: Any) -> str:
    """A stored time as an agent reads it. SQLite hands back its own UTC text."""
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def contact_for(host: str) -> Optional[Dict[str, str]]:
    """`{email?, page_url?, source, checked_at}` for a store, with at least one of the first two, or None. Raises on a
    database error: the caller decides what an unreadable contact means."""
    row = await database.fetch_one(_CONTACT, {"host": fold(host)})
    if row is None:
        return None
    found: Dict[str, str] = {}
    if row["email"]:
        found["email"] = row["email"]
    if row["page_url"] and _page_of(host, row["page_url"]):
        found["page_url"] = row["page_url"]
    if not found:
        return None
    return {**found, "source": "store_page", "checked_at": _utc(row["checked_at"])}
