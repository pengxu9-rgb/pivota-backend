"""Save each store's customer service contact, and keep it fresh (db/store_support_contacts.py, migration 343).

The reading is jobs/store_support_contact_check.py's: the same six pages at most, one request at a time, the same
robots.txt, address guards, shared budget and stop rules. This job decides WHICH stores are read, WHAT is kept, and WHEN
A STORE HAS BEEN ASKED ENOUGH: once a page has shown a sure address, not merely any address.

WHICH STORES. With `--after-orders`, the stores a buyer completed an order at in the last `ORDER_DAYS` days, and no other:
this is the run that repeats (infra/gcp/setup_store_support_contact_job.sh, every ten minutes), so a store is asked
because somebody bought there, and the agent finds the contact on the order it reads next. Nothing bought, nothing read.
Without it, by hand: every store with a completed order, then the merchant directory. At most `--limit` a run.

A store is due when it was never tried, when its last whole read is `contacts.REFRESH_DAYS` (90) old, or when a read that
did not finish is `RETRY_DAYS` old. Stores seldom change this address, so an order at a store read last month asks it
nothing. Never-tried stores go first, then the ones tried longest ago. A contact is served for `contacts.SERVE_DAYS`
(365) after it was last seen: a buyer may need the store long after the order.

WHAT IS KEPT (`contact_of`).
  * The email. A SURE one first (`is_sure`): on the store's own, its brand's or a help desk's domain, in a mailbox whose
    every word means support or a general desk ("eu.support" does, "cs.lewis" does not, and no sales desk does). With none on any
    page, THE STORE'S WORD COUNTS: the best address it publishes on these pages, whatever the name or domain. Many
    stores answer from a desk with a name of its own, a parent company's domain or a free mailbox. In both cases THE
    CONTACT POLICY PAGE WINS over the refund policy, and both over the other contact pages. An address for press, privacy
    and the like, or of a company that only serves the store (payment, delivery, reviews), is never kept
    (`check.candidates`, `check._OTHER_COMPANIES`).
  * The contact page: the first contact page that showed some way to reach the store (an address of any kind, a phone link,
    a form), by the store's own address of it. A store that moved forwards that address itself; where it leads only to
    the front of the new domain, no link is kept. A page that showed none of them is not kept: it may be an empty or "not found" page. The refund policy is
    never the contact page.
  * NO ADDRESS NOBODY CAN WRITE TO. Stores publish addresses with a typing mistake in the domain, or on a domain that
    was never set up for mail. Before an address is chosen, its domain is looked up (`receives_mail`); if it cannot
    receive mail, the next best address is taken, the reading goes on as if the page had not shown this one, and the
    contact page kept is, if there is one, a page that shows another way to reach the store. A lookup that fails says
    nothing, so the address stays. Only this job looks domains up, never the read of an order.

A WHOLE READ (`is_whole`) REPLACES THE CONTACT. It is whole when every page asked gave an answer, or when it found a sure
email and every page that is trusted more did: no later page could change that. ANY OTHER READ (the store refused us, did not
answer, sent us in circles or answered with something that is no page) never replaces a contact seen lately; what
it found is kept only where there is none (`contacts.save_try`). A read cut short by OUR limits is not recorded at all,
so the store is still due.

OFF UNLESS STORE_SUPPORT_CONTACT_SAVE_ENABLED IS ON, and only from the crawl job: the check's own refusals apply, and
the table must be readable before the first store is asked. Each refusal is one line, exit 2.

OUTPUT (stdout): the check's SUPCON_ lines, then

    SUPSAVE_SUM {"due":n,"left":n,"saved":n,"with_email":n,"with_page":n,"with_neither":n,"kept":n,"failed":n,
                 "no_mail":n,"mail_unknown":n}

`saved` whole reads written, and `with_*` what they found; `kept` the other reads written; `failed` writes the database
refused; `left` due stores this run did not read (its limit, or it ended early). `no_mail` written stores where a better
address was passed over because its domain cannot receive mail, and `mail_unknown` those whose saved address could not be
looked up; many of these mean the lookup itself does not work. No address is ever printed.
`SAVE_FAILURES_STOP` failed writes in a row end the run: reading a store whose contact cannot be saved is a wasted request.

EXIT 0 every planned store was read and every write kept; 2 refused, nothing read; 3 the run ended early, or a
write failed.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from typing import AbstractSet, Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import dns.name
import dns.resolver

from db import store_support_contacts as contacts
from jobs import store_support_contact_check as check
from jobs.merchant_protocol_profile_census import plan_domains, split_entries

logger = logging.getLogger(__name__)

FLAG = "STORE_SUPPORT_CONTACT_SAVE_ENABLED"
DISABLED_LINE = f"SUPSAVE_DISABLED {FLAG} is off; nothing was read"
REFUSED_PREFIX, SUM_PREFIX = "SUPSAVE_REFUSED ", "SUPSAVE_SUM "

RETRY_DAYS = 1
#: How long after an order `--after-orders` still tries its store: a first try and a few more, one a day.
ORDER_DAYS = 7
SAVE_FAILURES_STOP = 3
MAIL_LOOKUP_S = 3.0
#: So many domains of one store that cannot receive mail, and none of its addresses is taken: a page made to keep us busy.
NO_MAIL_STOP = 5

#: Stores with a completed order, on either rail that places them today. A new rail is added to both statements.
_ORDERED_AT = ("SELECT merchant_domain FROM a2a_rail_purchases WHERE state = 'completed'"
               " UNION SELECT merchant_domain FROM reap_agentic_purchases WHERE state = 'completed'")
#: The same, of the last `ORDER_DAYS` days. `terminal_at` is when the purchase ended.
_LATELY = f"state = 'completed' AND {contacts.age_seconds('terminal_at')} <= {ORDER_DAYS * 86400}.0"
_ORDERED_LATELY = (f"SELECT merchant_domain FROM a2a_rail_purchases WHERE {_LATELY}"
                   f" UNION SELECT merchant_domain FROM reap_agentic_purchases WHERE {_LATELY}")

#: Words that may stand beside a support or general word and are no part of a name.
_BESIDE = frozenset({"us", "usa", "uk", "eu", "au", "nz", "global", "intl", "international", "desk", "dept", "department"})
#: A sales desk is no surer than any other address a store publishes: it often answers only other companies.
_WORDS = (check._SUPPORT | check._GENERAL | _BESIDE) - {"sales"}
#: The answers a page can give that say what the store publishes there.
_SETTLED = check._NO_PAGE | {200, check.CODE_MOVED, check.CODE_OTHER_PAGE, check.CODE_ROBOTS_DISALLOWED}


# ── what is kept ────────────────────────────────────────────────────────────────────────────────────────────


def is_plain(local: str, store: str) -> bool:
    """Whether every word of a mailbox name is one we know, or the store's own name. One known word is not enough: the
    others may be a person's name. Words run together count only from four letters ("customerhelp"): shorter ones make up
    names ("hieu" is no "hi" and "eu")."""
    names = {check.store_root(store).partition(".")[0].replace("-", ""), check._brand(check.store_root(store))}
    words = _WORDS | names
    joined = re.compile("(?:" + "|".join(sorted(map(re.escape, (w for w in words if len(w) >= 4)), key=len, reverse=True)) + ")+")
    pieces = [p for p in (w.strip("0123456789") for w in re.split(r"[^a-z0-9]+", local.lower())) if p]
    return bool(pieces) and all(p in words or joined.fullmatch(p) is not None for p in pieces)


def is_sure(address: str, domain_kind: str, store: str) -> bool:
    """Whether an address is the store's support or general desk by its own look, whatever the page says about it."""
    return domain_kind in ("own", "brand", "helpdesk") and is_plain(address.rpartition("@")[0], store)


def _domain(address: str) -> str:
    return address.rpartition("@")[2]


def receives_mail(domain: str) -> Optional[bool]:
    """Whether a domain can receive mail. None: we could not find out, and that is not a no (the same three answers as
    services/official_domain_liveness.py, which asks for a web address instead).

    A DOMAIN THAT NAMES NO MAIL SERVER COUNTS AS A NO. The mail standard would then try the domain's web address, but a
    store's web address is its shop platform's, and that takes no mail. If a store does receive mail that way, it loses
    its email here and keeps its contact page; the other mistake sends the buyer's mail nowhere. A domain that says it
    takes no mail (a single "." as its server) is a no as well."""
    try:
        servers = dns.resolver.Resolver().resolve(f"{domain}.", "MX", lifetime=MAIL_LOOKUP_S, search=False)
        return any(server.exchange != dns.name.root for server in servers)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return False
    except Exception:  # noqa: BLE001 - a timeout, a broken server, a name that is none: not an answer
        return None


def contact_of(store: str, shown: Mapping[str, check.Shown], no_mail: AbstractSet[str] = frozenset()) -> contacts.Contact:
    """The contact to give out, from what the pages that answered showed. `check.PAGES` is the order of trust. Addresses
    on the domains in `no_mail` are passed over."""
    found = [(page, pick) for page in check.PAGES if page in shown for pick in shown[page].picks
             if len(pick.address) <= contacts.MAX_EMAIL_CHARS and _domain(pick.address) not in no_mail
             and check._registered(_domain(pick.address)) not in check._OTHER_COMPANIES]
    page, pick = next((f for f in found if is_sure(f[1].address, f[1].dom, store)), found[0] if found else (None, None))
    email = {} if pick is None else {
        "email": pick.address, "email_domain": pick.dom, "email_role": pick.role, "email_page": page}
    pages = [shown[p] for p in check.PAGES if p != check.POLICY_REFUND and p in shown and shown[p].contact]
    # A page whose every address is dead and that shows nothing else is the last choice, not none: it is still the store's
    # contact page, and may hold what this job cannot see (a chat).
    helps = [p for p in pages if p.other or any(_domain(pick.address) not in no_mail for pick in p.picks)]
    page_url = next((p.url for p in (*helps, *pages)), None)
    return contacts.Contact(**email, page_url=page_url)


def is_whole(store: str, row: Mapping[str, Any], contact: contacts.Contact) -> bool:
    """Whether the read says what the store publishes now: every page asked gave an answer, or, once a sure email is found,
    every page that would have won over the one it was found on."""
    codes = row["pages"]
    trusted = list(check.PAGES)
    if contact.email is not None and is_sure(contact.email, contact.email_domain, store):
        trusted = trusted[:trusted.index(contact.email_page) + 1]
    return bool(codes) and all(codes[p] in _SETTLED for p in trusted if p in codes)


class Saver:
    """`check.run`'s `save`: writes one store, and says when writing has stopped working."""

    def __init__(self, mail: Callable[[str], Optional[bool]] = receives_mail) -> None:
        self.counts = dict.fromkeys(
            ("saved", "with_email", "with_page", "with_neither", "kept", "failed", "no_mail", "mail_unknown"), 0)
        self._failed_in_a_row = 0
        self._lookup = mail
        self._mail: Dict[str, Optional[bool]] = {}  # every domain is looked up once a run, whatever came back

    async def contact(self, store: str, shown: Mapping[str, check.Shown]) -> contacts.Contact:
        """`contact_of`, without the addresses whose domain cannot receive mail. Looks up only what would be saved."""
        no_mail: Set[str] = set()
        while True:
            found = contact_of(store, shown, no_mail)
            if found.email is None:
                return found
            domain = _domain(found.email)
            if domain not in self._mail:
                self._mail[domain] = await asyncio.to_thread(self._lookup, domain)
            if self._mail[domain] is not False:
                return found
            no_mail.add(domain)
            if len(no_mail) >= NO_MAIL_STOP:
                no_mail.update(_domain(pick.address) for page in shown.values() for pick in page.picks)

    async def enough(self, store: str, shown: Dict[str, check.Shown]) -> bool:
        found = await self.contact(store, shown)
        return found.email is not None and is_sure(found.email, found.email_domain, store)

    async def __call__(self, store: str, row: Dict[str, Any], shown: Dict[str, check.Shown]) -> bool:
        contact = await self.contact(store, shown)
        whole = is_whole(store, row, contact)
        try:
            if whole:
                await contacts.save_read(store, contact, outcome=row["out"])
            else:
                await contacts.save_try(store, contact)
        except Exception as exc:  # noqa: BLE001 - counted; the message could hold the address, so only its type is logged
            logger.warning("store_support_contact_refresh: not saved host=%s error_type=%s", store, type(exc).__name__)
            self.counts["failed"] += 1
            self._failed_in_a_row += 1
            return self._failed_in_a_row < SAVE_FAILURES_STOP
        self._failed_in_a_row = 0
        self.counts["saved" if whole else "kept"] += 1
        self.counts["no_mail"] += contact.email != contact_of(store, shown).email
        self.counts["mail_unknown"] += contact.email is not None and self._mail[_domain(contact.email)] is None
        if whole:
            self.counts["with_email"] += contact.email is not None
            self.counts["with_page"] += contact.page_url is not None
            self.counts["with_neither"] += contact.email is None and contact.page_url is None
        return True


# ── which stores ────────────────────────────────────────────────────────────────────────────────────────────


def due(stores: Sequence[Optional[str]], tried: Mapping[str, contacts.Tried]) -> List[str]:
    """The stores to read, the most wanted first. `stores` comes from `plan_domains`: www folded, no duplicates, and None
    for an entry that is no public hostname."""
    ranked: List[Tuple[float, int, str]] = []
    for place, store in enumerate(stores):
        if store is None:
            continue
        last = tried.get(store)
        if last is None:
            ranked.append((float("-inf"), place, store))
        elif last.age_seconds >= (RETRY_DAYS if last.outcome == contacts.UNREAD else contacts.REFRESH_DAYS) * 86400:
            ranked.append((-last.age_seconds, place, store))
    return [store for _age, _place, store in sorted(ranked)]


async def _ordered_at(lately: bool = False) -> List[str]:
    from db.database import database  # noqa: PLC0415 - nothing before this needs it

    if lately:
        rows = await database.fetch_all(_ORDERED_LATELY)
    else:
        rows = await database.fetch_all(_ORDERED_AT)
    return [row["merchant_domain"] for row in rows if row["merchant_domain"]]


# ── the run ─────────────────────────────────────────────────────────────────────────────────────────────────


async def amain(args: Any, *, out: Callable[[str], None], database: Callable[[], Any] = check._database,
                directory: Callable[[], Awaitable[List[str]]] = check._directory,
                ordered_at: Callable[[bool], Awaitable[List[str]]] = _ordered_at,
                mail: Callable[[str], Optional[bool]] = receives_mail, **seams: Any) -> int:
    def refuse(why: str) -> int:
        out(f"{REFUSED_PREFIX}{why}; nothing was read")
        return check.EXIT_REFUSED

    if not 0 < args.budget_seconds <= check.MAX_BUDGET_S:
        return refuse("bad_budget")
    if not 0 < args.limit <= check.MAX_DOMAINS:
        return refuse(f"bad_limit it must be 1 to {check.MAX_DOMAINS}")
    if args.after_orders and args.domains.strip():
        return refuse("sources give either --after-orders or --domains")
    why = check.crawl_refusal()
    if why:
        return refuse(why)
    async with check._refusable(database()) as failed:
        if failed:
            return refuse(f"database_unavailable error_type={failed}")
        try:
            tried = await contacts.tried()
        except Exception as exc:  # noqa: BLE001 - a line and an exit code, never a traceback
            return refuse(f"table_unreadable {contacts.TABLE} error_type={type(exc).__name__}")
        if args.domains.strip():
            # Named stores are read now, due or not: a person asked for them.
            planned = [d for d in plan_domains(split_entries(args.domains, None)) if d is not None]
            if len(planned) > args.limit:
                return refuse(f"too_many_domains n={len(planned)} max={args.limit}")
        else:
            try:
                ordered = await ordered_at(args.after_orders)
                stores = plan_domains(ordered if args.after_orders else [*ordered, *await directory()])
            except Exception as exc:  # noqa: BLE001
                return refuse(f"stores_unreadable error_type={type(exc).__name__}")
            planned = due(stores, tried)
        saver = Saver(mail)
        stopped = None
        if planned:
            stopped = (await check.run(planned[:args.limit], out=out, save=saver, budget_s=args.budget_seconds,
                                       **seams))["stopped"]
        done = saver.counts
        out(check._line(SUM_PREFIX, {
            "due": len(planned), "left": len(planned) - done["saved"] - done["kept"] - done["failed"], **done}))
        return check.EXIT_PARTIAL if stopped or done["failed"] else check.EXIT_OK


def is_enabled() -> bool:
    return str(os.getenv(FLAG) or "").strip().lower() in ("1", "true", "on", "yes")


def main(argv: Optional[List[str]] = None, *, out: Callable[[str], None] = check._print, **seams: Any) -> int:
    # The switch comes first: off means no argument parsing, no database, no socket.
    if not is_enabled():
        out(DISABLED_LINE)
        return check.EXIT_OK

    import argparse  # noqa: PLC0415 - only the CLI needs it

    parser = argparse.ArgumentParser(
        prog="python -m jobs.store_support_contact_refresh",
        description="Save the customer service contact of the stores that are due. Prints no address.")
    parser.add_argument("--domains", default="", help="only these comma-separated stores, due or not")
    parser.add_argument("--after-orders", action="store_true",
                        help=f"only stores with an order completed in the last {ORDER_DAYS} days")
    parser.add_argument("--limit", type=int, default=check.MAX_DOMAINS, help="at most this many stores (default %(default)s)")
    parser.add_argument("--budget-seconds", type=float, default=check.DEFAULT_BUDGET_S,
                        help="start no request this long after the first (default %(default)s)")
    args = parser.parse_args(argv)
    with check.quiet_http_logs():
        return asyncio.run(amain(args, out=out, **seams))


if __name__ == "__main__":
    sys.exit(main())
