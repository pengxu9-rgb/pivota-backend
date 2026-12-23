"""Save each store's customer service contact, and keep it fresh (db/store_support_contacts.py, migration 343).

The reading is jobs/store_support_contact_check.py's, unchanged: the same pages, one request at a time, the same
robots.txt, address guards, shared budget and stop rules. This job decides WHICH stores are read and WHAT is kept.

WHICH STORES. The stores buyers have completed an order at, then the merchant directory; at most `--limit` a run.
A store is due when it was never tried, when its last whole read is `REFRESH_DAYS` old, or when a read that did not
finish is `RETRY_DAYS` old. Never-tried stores go first, then the ones tried longest ago. A contact is served for
`SERVE_DAYS` (30) after it was last seen, so a run at least every week gives each store more than one chance.

WHAT IS KEPT (`contact_of`).
  * The email: on the store's own, its brand's or a help desk's domain, in a support or general mailbox. THE CONTACT
    POLICY PAGE WINS over the refund policy, and both over the other contact pages, also when they name different
    addresses. A free mailbox, a name that may be a person's and an unrelated domain are never kept.
  * The contact page: the first contact page that showed some way to reach the store (an address of any kind, a phone link,
    a form). A page that showed none of them is not kept: it may be an empty or "not found" page. The refund policy is
    never the contact page.

A READ THAT BROKE OFF (the store refused us, or did not answer) keeps only what it did find: an email found before it broke
off is saved; with none, the contact found by an earlier read stays as it was. A read cut short by OUR limits is not
recorded at all, so the store is still due.

OFF UNLESS STORE_SUPPORT_CONTACT_SAVE_ENABLED IS ON, and only from the crawl job: the check's own refusals apply, and
the table must be readable before the first store is asked. Each refusal is one line, exit 2.

OUTPUT (stdout): the check's SUPCON_ lines, then

    SUPSAVE_SUM {"due":n,"left":n,"saved":n,"with_email":n,"with_page":n,"with_neither":n,"kept":n,"failed":n}

`saved` whole reads written; `kept` broken-off reads, where only the try was written; `failed` writes the database
refused; `left` due stores this run did not read (its limit, or it ended early). No address is ever printed. `SAVE_FAILURES_STOP` failed writes in a
row end the run: reading a store whose contact cannot be saved is a wasted request.

EXIT 0 every planned store was read and every write kept; 2 refused, nothing read; 3 the run ended early, or a
write failed.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from db import store_support_contacts as contacts
from jobs import store_support_contact_check as check
from jobs.merchant_protocol_profile_census import plan_domains, split_entries

logger = logging.getLogger(__name__)

FLAG = "STORE_SUPPORT_CONTACT_SAVE_ENABLED"
DISABLED_LINE = f"SUPSAVE_DISABLED {FLAG} is off; nothing was read"
REFUSED_PREFIX, SUM_PREFIX = "SUPSAVE_REFUSED ", "SUPSAVE_SUM "

REFRESH_DAYS = 14
RETRY_DAYS = 3
SAVE_FAILURES_STOP = 3

#: Stores with a completed order. The A2A rail only: the other rails buy from stores already in the directory.
_ORDERED_AT = "SELECT DISTINCT merchant_domain FROM a2a_rail_purchases WHERE state = 'completed'"


# ── what is kept ────────────────────────────────────────────────────────────────────────────────────────────


def contact_of(shown: Mapping[str, check.Shown]) -> contacts.Contact:
    """The contact to give out, from what the pages that answered showed. `check.PAGES` is the order of trust."""
    email: Dict[str, str] = {}
    for page in (p for p in check.PAGES if p in shown):
        pick = next((p for p in shown[page].picks if p.dom in contacts.EMAIL_DOMAINS and p.role in contacts.EMAIL_ROLES
                     and len(p.address) <= contacts.MAX_EMAIL_CHARS), None)
        if pick is not None:
            email = {"email": pick.address, "email_domain": pick.dom, "email_role": pick.role, "email_page": page}
            break
    page_url = next((shown[p].url for p in check.PAGES if p != check.POLICY_REFUND and p in shown and shown[p].contact), None)
    return contacts.Contact(**email, page_url=page_url)


class Saver:
    """`check.run`'s `save`: writes one store, and says when writing has stopped working."""

    def __init__(self) -> None:
        self.counts = dict.fromkeys(("saved", "with_email", "with_page", "with_neither", "kept", "failed"), 0)
        self._failed_in_a_row = 0

    async def __call__(self, store: str, row: Dict[str, Any], shown: Dict[str, check.Shown]) -> bool:
        contact = contact_of(shown)
        whole = row["out"] != contacts.UNREAD and (row["err"] is None or contact.email is not None)
        try:
            if whole:
                await contacts.save_read(store, contact, outcome=row["out"])
            else:
                await contacts.save_try(store)
        except Exception as exc:  # noqa: BLE001 - counted; the message could hold the address, so only its type is logged
            logger.warning("store_support_contact_refresh: not saved host=%s error_type=%s", store, type(exc).__name__)
            self.counts["failed"] += 1
            self._failed_in_a_row += 1
            return self._failed_in_a_row < SAVE_FAILURES_STOP
        self._failed_in_a_row = 0
        self.counts["saved" if whole else "kept"] += 1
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
        elif last.age_seconds >= (RETRY_DAYS if last.outcome == contacts.UNREAD else REFRESH_DAYS) * 86400:
            ranked.append((-last.age_seconds, place, store))
    return [store for _age, _place, store in sorted(ranked)]


async def _ordered_at() -> List[str]:
    from db.database import database  # noqa: PLC0415 - nothing before this needs it

    return [row["merchant_domain"] for row in await database.fetch_all(_ORDERED_AT) if row["merchant_domain"]]


# ── the run ─────────────────────────────────────────────────────────────────────────────────────────────────


async def amain(args: Any, *, out: Callable[[str], None], database: Callable[[], Any] = check._database,
                directory: Callable[[], Awaitable[List[str]]] = check._directory,
                ordered_at: Callable[[], Awaitable[List[str]]] = _ordered_at, **seams: Any) -> int:
    def refuse(why: str) -> int:
        out(f"{REFUSED_PREFIX}{why}; nothing was read")
        return check.EXIT_REFUSED

    if not 0 < args.budget_seconds <= check.MAX_BUDGET_S:
        return refuse("bad_budget")
    if not 0 < args.limit <= check.MAX_DOMAINS:
        return refuse(f"bad_limit it must be 1 to {check.MAX_DOMAINS}")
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
                stores = plan_domains([*await ordered_at(), *await directory()])
            except Exception as exc:  # noqa: BLE001
                return refuse(f"stores_unreadable error_type={type(exc).__name__}")
            planned = due(stores, tried)
        saver = Saver()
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
    parser.add_argument("--limit", type=int, default=check.MAX_DOMAINS, help="at most this many stores (default %(default)s)")
    parser.add_argument("--budget-seconds", type=float, default=check.DEFAULT_BUDGET_S,
                        help="start no request this long after the first (default %(default)s)")
    args = parser.parse_args(argv)
    with check.quiet_http_logs():
        return asyncio.run(amain(args, out=out, **seams))


if __name__ == "__main__":
    sys.exit(main())
