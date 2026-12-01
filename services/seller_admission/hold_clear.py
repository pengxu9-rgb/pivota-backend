"""A person clears a whole seller (ADR-033 Amendment 2; owner, 2026-12-01: "Hold whole seller").

A hold or a withdrawal of one brand stops a seller for agents in every brand and market (migration 304). This is the one
action that lifts that for the seller's OTHER brand keys: an append-only row in
`seller_admission_seller_clears`, with the person, a typed reason, the owner's go and the ids of the records it clears. It
releases nothing by itself: the brand key that was held or withdrawn stays down for agents in every market (a person's
record serves it, market by market), and a hold or withdrawal after the clear stops the whole seller again.

THE PERSON NAMES THE RECORDS. The seller's lock is taken first, the records that stand are read under it, and any other
list than the caller's is refused, so a hold that arrived after the person looked is never cleared unseen. The table's
trigger holds the same rule.

Who may call it: a signed-in admin, through routes/admin_seller_hold_clear.py only. Never an agent: the table's trigger
refuses a transaction marked as one, and no agent path imports this module. A token names a person as far as whoever
signed it says so; that it is their own is procedure (docs/runbooks/seller_hold_clear.md), not something checked here.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Sequence

import db.database as _db_core
from db.database import database
from services.seller_admission.domain import seller_registrable_domain

#: A clear waits for a writer of the same seller this long, then answers 503.
LOCK_TIMEOUT_MS = 2000
_LOCK_TIMEOUT_SQL = "SELECT set_config('lock_timeout', :ms, true)"
_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended('seller_admission:' || CAST(:d AS TEXT), 0))"
_STANDING_SQL = """
SELECT public.seller_admission_standing_ids(CAST(:d AS TEXT)) AS ids,
       public.seller_registrable_domain(CAST(:host AS TEXT)) AS domain_key
"""
_KINDS_SQL = """
SELECT count(*) FILTER (WHERE a.withdrawn_at IS NULL) AS held, count(*) FILTER (WHERE a.withdrawn_at IS NOT NULL) AS withdrawn
FROM public.seller_admissions a WHERE a.id = ANY(CAST(:ids AS BIGINT[]))
"""
_CLEAR_SQL = """
INSERT INTO public.seller_admission_seller_clears (selling_domain, cleared_by, cleared_by_email, reason, owner_go_ref, record_ids)
VALUES (:d, :by, :email, :reason, :go, CAST(:ids AS BIGINT[]))
RETURNING id, to_char(cleared_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS cleared_at
"""

#: A message a person can look up: an https link to it, or its UTC minute and where it is. Printable ASCII only. The table's
#: CHECK says the same; owner_go_is_a_message also asks that the minute is a real one and not in the future.
OWNER_GO_REF = re.compile(r"(?=.{18,480}\Z)(?:https://[!-~]+|[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z [!-~]{2}[ -~]*)")
MIN_REASON = 20
MAX_REASON = 2000
ACTOR = re.compile(r"[!-~]{1,200}")
EMAIL = re.compile(r"(?=.{3,320}\Z)[!-~]+@[!-~]+")
#: Subjects and emails a token can carry that are not a person (utils.auth).
NOT_A_PERSON = frozenset({"admin_key", "test-user", "admin_key@local"})
_FILLER = re.compile(r"[<>{}\[\]]|\b(?:todo|tbd|lorem|ipsum|placeholder|n/?a|asdf|xxx+|test reason|reason here|your reason)\b", re.I)


def is_a_person(actor: str, email: str) -> bool:
    return bool(ACTOR.fullmatch(actor) and EMAIL.fullmatch(email)
                and not {actor.lower(), email.lower()} & NOT_A_PERSON)


def reason_is_typed(reason: str) -> bool:
    """A reason a person wrote about this store: long enough, printable, several different words, no template in it."""
    if not reason.isprintable():
        return False
    text = " ".join(unicodedata.normalize("NFKC", reason).split())
    words = re.findall(r"[^\W\d_]{2,}", text.lower())
    # Both lengths: the table's CHECK measures what was typed (a ligature can be one character typed and many words read).
    typed = len(reason.strip(" "))
    return (MIN_REASON <= typed <= MAX_REASON and len(text) >= MIN_REASON and len(set(words)) >= 4
            and not _FILLER.search(text))


def owner_go_is_a_message(ref: str) -> bool:
    if not OWNER_GO_REF.fullmatch(ref):
        return False
    if ref.startswith("https://"):
        return True
    try:
        at = datetime.strptime(ref[:17], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return at <= datetime.now(timezone.utc) + timedelta(minutes=5)


class ClearRefused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def clear_seller(*, host: str, reason: str, owner_go_ref: str, record_ids: Sequence[int], actor: str,
                       actor_email: str) -> Dict[str, Any]:
    if not is_a_person(actor, actor_email):
        raise ClearRefused("not_a_person")
    if not reason_is_typed(reason):
        raise ClearRefused("reason_not_typed")
    if not owner_go_is_a_message(owner_go_ref):
        raise ClearRefused("owner_go_not_a_message")
    if not _db_core.IS_POSTGRES:
        raise ClearRefused("unavailable")
    domain = seller_registrable_domain(host) if host.isprintable() else None
    if domain is None:
        raise ClearRefused("unregistrable_domain")
    ids: List[int] = sorted(set(record_ids))
    # Named, not the role's default: the table refuses a clear at any other level.
    async with database.transaction(isolation="read_committed"):
        await database.fetch_val(_LOCK_TIMEOUT_SQL, {"ms": str(LOCK_TIMEOUT_MS)})
        await database.fetch_val(_LOCK_SQL, {"d": domain})
        row = dict(await database.fetch_one(_STANDING_SQL, {"host": host, "d": domain}))
        if row["domain_key"] != domain:
            raise ClearRefused("key_mismatch_database")
        standing = [int(i) for i in row["ids"]]
        if not standing:
            raise ClearRefused("nothing_to_clear")
        if ids != standing:
            raise ClearRefused("records_changed")
        kinds = dict(await database.fetch_one(_KINDS_SQL, {"ids": standing}))
        made = dict(await database.fetch_one(
            _CLEAR_SQL, {"d": domain, "by": actor, "email": actor_email, "reason": reason, "go": owner_go_ref,
                         "ids": standing}))
    return {"clear_id": int(made["id"]), "selling_domain": domain, "cleared_at": made["cleared_at"],
            "record_ids": standing, "held_records": int(kinds["held"]), "withdrawn_records": int(kinds["withdrawn"]),
            "cleared_by": actor}
