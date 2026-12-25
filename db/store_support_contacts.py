"""db/store_support_contacts.py -- the customer service contact each store publishes, for a buyer who has placed an
order there (migration 343, hand-applied).

ONE ROW PER STORE HOST (`fold`: lower case, one leading www. dropped, as `_merchant_domain_key` names a merchant). It
is written only by jobs/store_support_contact_refresh.py, from the store's own public pages, and read only by
`contact_for`. No order, buyer or purchase is named here.

THE STORE'S WORD COUNTS. `Contact.email` is the address the store publishes for its customers on its own contact or refund
page, whatever its domain and mailbox name: many stores answer from a parent company's domain, a free mailbox or a desk
with a name of its own. `email_domain` and `email_role` keep what kind it is, so a kind can be withheld later. The job
chooses it, and never an address the page gives for something else (press, privacy, another company's desk).

A READ IS WHOLE, OR IT CHANGES NO CONTACT SEEN LATELY.
  * `save_read`, after a read that says what the store publishes now, replaces the contact: an address the pages no
    longer show is gone at once.
  * `save_try`, after a read the store refused or broke off, records that we tried. What it did find is kept only where
    there is little to lose: no contact yet, one not seen for `REFRESH_DAYS`, or the very same one, seen again.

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
#: A store seldom changes this contact: a new order there asks its pages again only after this long.
REFRESH_DAYS = 90
#: A contact not seen on the store's pages for this long is not given out.
SERVE_DAYS = 365
#: The outcome of a try that did not finish; every other outcome belongs to a whole read.
UNREAD = "unread"

EMAIL_DOMAINS = frozenset({"own", "brand", "helpdesk", "free", "unsure"})
EMAIL_ROLES = frozenset({"support", "general", "other"})
MAX_EMAIL_CHARS = 254
MAX_URL_CHARS = 320


@dataclass(frozen=True)
class Contact:
    """What one whole read found. All four email fields, or none."""

    email: Optional[str] = None
    email_domain: Optional[str] = None  # own | brand | helpdesk | free (gmail and the like) | unsure (any other)
    email_role: Optional[str] = None    # support | general | other (a name that says neither)
    email_page: Optional[str] = None    # which page showed it
    page_url: Optional[str] = None      # a contact page a buyer can open


class Tried(NamedTuple):
    outcome: str
    age_seconds: float  # since the last try, whole or not


def fold(host: Any) -> str:
    return str(host or "").strip().lower().removeprefix("www.")


def age_seconds(column: str) -> str:
    """SQL for the seconds since a stored time."""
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
_KEEP_FOUND = f"""
    UPDATE store_support_contacts
       SET email = :email, email_domain = :email_domain, email_role = :email_role, email_page = :email_page,
           page_url = :page_url, checked_at = CURRENT_TIMESTAMP
     WHERE store_host = :host
       AND (checked_at IS NULL OR {age_seconds('checked_at')} > {REFRESH_DAYS * 86400}.0 OR (email IS NULL AND page_url IS NULL)
            OR (COALESCE(email, '') = :same_email AND COALESCE(page_url, '') = :same_page))
"""
_TRIED = f"SELECT store_host, outcome, {age_seconds('tried_at')} AS age_seconds FROM store_support_contacts"
_CONTACT = f"""
    SELECT email, page_url, checked_at FROM store_support_contacts
     WHERE store_host = :host AND withheld_at IS NULL AND checked_at IS NOT NULL
       AND {age_seconds('checked_at')} <= {SERVE_DAYS * 86400}.0
"""


def _values(host: str, contact: Contact) -> Dict[str, Optional[str]]:
    """The contact as it is stored. Raises on one that is not whole or not of a known kind."""
    kinds = (contact.email_domain, contact.email_role, contact.email_page)
    if contact.email is None:
        usable = kinds == (None, None, None)
    else:
        usable = (len(contact.email) <= MAX_EMAIL_CHARS and contact.email_domain in EMAIL_DOMAINS
                  and contact.email_role in EMAIL_ROLES and bool(contact.email_page))
    if not usable or not (contact.page_url is None or _page_of(host, contact.page_url)):
        raise ValueError("not a contact that may be given out")
    return {"host": fold(host), "email": contact.email, "email_domain": contact.email_domain,
            "email_role": contact.email_role, "email_page": contact.email_page, "page_url": contact.page_url}


async def save_read(host: str, contact: Contact, *, outcome: str) -> None:
    """A whole read: what it found replaces what was there. Raises on a database error."""
    if outcome == UNREAD:
        raise ValueError("a read that did not finish is a try")
    await database.execute(_SAVE_READ, {**_values(host, contact), "outcome": outcome})


async def save_try(host: str, found: Contact = Contact()) -> None:
    """A read the store refused or broke off, and what it found before that. Raises on a database error."""
    values = _values(host, found)
    await database.execute(_SAVE_TRY, {"host": values["host"], "outcome": UNREAD})
    if found.email or found.page_url:
        await database.execute(_KEEP_FOUND, {**values, "same_email": found.email or "", "same_page": found.page_url or ""})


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
