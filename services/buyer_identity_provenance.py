"""Restrictive provenance from the gateway or a signed checkout intent.

An agent's contact assertion is neither ownership nor permission to send a
bearer link. A saved account may own an order without proving the recipient.
Never infer recipient confirmation from a buyer reference or an email match.
"""
import json

from sqlalchemy import func

KEY = "buyer_identity_provenance"
ASSERTED = "agent_asserted"


def restrict_intent(token, parent, requested):
    # Do not remove a restriction when a child token is minted after rollback.
    if requested == ASSERTED or (isinstance(parent, dict) and parent.get(KEY) == ASSERTED):
        token[KEY] = ASSERTED


def bind_order(metadata, token, agent_user):
    token = token if isinstance(token, dict) else {}
    if token.get(KEY) == ASSERTED:
        metadata[KEY] = ASSERTED
    if metadata.get(KEY) != ASSERTED:
        return
    # Caller fields and X-Buyer-Ref do not identify a verified guest.
    for key in ("buyer_ref", "buyerRef", "agent_user_ref", "agentUserRef"):
        metadata.pop(key, None)
    ref = getattr(agent_user, "agent_user_ref", None)
    if not ref and token.get("agent_user_ref_verified") is True:
        ref = token.get("agent_user_ref")
    if ref:
        metadata["agent_user_ref"] = ref


def asserted(order):
    metadata = order.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return True  # unreadable provenance is not evidence of a safe recipient
    return isinstance(metadata, dict) and metadata.get(KEY) == ASSERTED


def email_lookup_allowed(table):
    # SQLAlchemy emits JSON_EXTRACT on SQLite and ->> on PostgreSQL.
    return func.coalesce(table.c.metadata[KEY].as_string(), "") != ASSERTED
