"""A person clears a whole seller (ADR-033 Amendment 2; owner, 2026-12-01: "Hold whole seller").

A hold or a withdrawal of one brand stops a seller for agents in every brand and market (migration 304). This is the one
action that lifts that for the seller's OTHER brands: an append-only row in `seller_admission_seller_clears`, with the
person, a typed reason and the owner's go. It releases nothing by itself: the held or withdrawn brand stays down until a
person decides it, and a hold or withdrawal after the clear stops the whole seller again.

Who may call it: a signed-in admin, through routes/admin_seller_hold_clear.py only. Never an agent: the table's trigger
refuses a transaction marked as one, and no agent path imports this module.
"""

from __future__ import annotations

import re
from typing import Any, Dict

import db.database as _db_core
from db.database import database
from services.seller_admission.domain import seller_registrable_domain

_STANDING_SQL = """
SELECT count(*) FILTER (WHERE a.withdrawn_at IS NULL) AS held,
       count(*) FILTER (WHERE a.withdrawn_at IS NOT NULL) AS withdrawn,
       public.seller_registrable_domain(CAST(:host AS TEXT)) AS domain_key
FROM public.seller_admissions a
WHERE a.selling_domain = :d
  AND public.seller_admission_blocked_at(a.tier, a.withdrawn_by, a.withdrawn_at, a.held_at) > coalesce(
      (SELECT max(c.cleared_at) FROM public.seller_admission_seller_clears c WHERE c.selling_domain = :d),
      CAST('-infinity' AS TIMESTAMPTZ))
"""
_CLEAR_SQL = """
INSERT INTO public.seller_admission_seller_clears (selling_domain, cleared_by, cleared_by_email, reason, owner_go_ref)
VALUES (:d, :by, :email, :reason, :go)
RETURNING id, cleared_at
"""


#: A message a person can look up: an https link to it, or its UTC minute and where it is. The table's CHECK says the same.
OWNER_GO_REF = re.compile(r"(?=.{18,480}\Z)(?:https://\S+|[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z \S{2}[^\x00-\x1f\x7f]*)")
MIN_REASON = 20
#: Subjects a token can carry that are not a person (utils.auth).
NOT_A_PERSON = frozenset({"admin_key", "test-user"})
_FILLER = re.compile(r"[<>{}\[\]]|\b(?:todo|tbd|lorem|ipsum|placeholder|n/?a|asdf|xxx+|test reason|reason here|your reason)\b", re.I)


def reason_is_typed(reason: str) -> bool:
    """A reason a person wrote about this store: long enough, several different words, no template left in it."""
    words = re.findall(r"[^\W\d_]{2,}", reason.lower())
    return len(reason.strip()) >= MIN_REASON and len(set(words)) >= 4 and not _FILLER.search(reason)


class ClearRefused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def clear_seller(*, host: str, reason: str, owner_go_ref: str, actor: str, actor_email: str) -> Dict[str, Any]:
    if not actor.strip() or actor in NOT_A_PERSON or "@" not in actor_email:
        raise ClearRefused("not_a_person")
    if not reason_is_typed(reason):
        raise ClearRefused("reason_not_typed")
    if not OWNER_GO_REF.fullmatch(owner_go_ref):
        raise ClearRefused("owner_go_not_a_message")
    if not _db_core.IS_POSTGRES:
        raise ClearRefused("unavailable")
    domain = seller_registrable_domain(host)
    if domain is None:
        raise ClearRefused("unregistrable_domain")
    async with database.transaction():
        row = dict(await database.fetch_one(_STANDING_SQL, {"host": host, "d": domain}))
        if row["domain_key"] != domain:
            raise ClearRefused("key_mismatch_database")
        if not row["held"] and not row["withdrawn"]:
            raise ClearRefused("nothing_to_clear")
        made = dict(await database.fetch_one(
            _CLEAR_SQL, {"d": domain, "by": actor, "email": actor_email, "reason": reason, "go": owner_go_ref}))
    return {"clear_id": int(made["id"]), "selling_domain": domain, "cleared_at": made["cleared_at"].isoformat(),
            "held_records": int(row["held"]), "withdrawn_records": int(row["withdrawn"]), "cleared_by": actor}
