"""What the buyer's AgenPaz page is told before they approve an A2A purchase: the name and shipping address that would go
to the store, and whether a payment token may exist (AGENPAS_SHIP_TO_ENABLED, default off, read per request).

ONLY for the gateway's internal read (routes/agent_internal_commerce_purchases.py), which adds it AFTER the shared view is
built. It is never in the view, the rail detail, an event or a webhook: the unified body copies its whole detail to the
agent (purchase_view.unified_body), and an address there would be in every read the agent keeps. Never logged.

  ship_to          only while the buyer is at, or about to reach, the approval (`quoting`, `awaiting_authorization`) and
                   only when the checkout could be sent: the same rule and the same values as the checkout's own
                   (a2a_rail_worker.checkout_ship_to). No email, no phone. Absent otherwise: the page then shows no
                   approve button (the gateway). Absent too for a row a person has to decide (any hold), for a VIC order
                   (it sends the stored address, not the checkout's) and when a value cannot be sent as text at all.
                   Some addresses are blocked for good: a value with no letter or digit, by the OLDER of the two Unicode
                   tables. Python 3.11 has 14.0: a name or line made only of letters assigned later (rare CJK extensions) is
                   nothing to it, though the gateway could draw it. Never the other way round.
  token_requested  yes / no, any state of an A2A purchase (a2a_rail_worker.token_requested).
"""

from __future__ import annotations

import os
import unicodedata
from typing import Any, Dict, Mapping

ENABLED_ENV = "AGENPAS_SHIP_TO_ENABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})
#: Rail states whose page leads to, or is, the approval.
SHIP_TO_STATES = frozenset({"quoting", "awaiting_authorization"})
#: The checkout's field -> the page's.
_NAMES = {"first_name": "first_name", "last_name": "last_name", "address1": "line1", "address2": "line2", "city": "city",
          "state": "region", "zip_code": "postal_code", "country": "country"}


#: What a reader cannot see though it is a letter, a mark or a symbol (Unicode's Default_Ignorable_Code_Point), and the blanks
#: that are not in it. The gateway holds the same set; tests/fixtures/agenpas_ship_to_text.json is in both repos.
_UNSEEN = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F),
    (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF), (0x2800, 0x2800), (0x1D159, 0x1D159), (0x13441, 0x13442),
)


#: The table the letter test below reads (this Python's). A letter assigned later is nothing to it: blocked, never shown unseen.
UNICODE_VERSION = unicodedata.unidata_version


def _unseen(char: str) -> bool:
    return any(first <= ord(char) <= last for first, last in _UNSEEN)


def reads_as_something(value: str) -> bool:
    """A letter or a digit somewhere that a reader can see: "-", a Hangul filler or a blank braille cell is nothing."""
    return any(unicodedata.category(c)[0] in "LN" and not _unseen(c) for c in value)


def _can_be_sent(value: str) -> bool:
    """A lone surrogate is no text: the answer would fail on it after the route has returned (and a card choice was recorded)."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def enabled() -> bool:
    return (os.getenv(ENABLED_ENV) or "").strip().lower() in _TRUTHY


def for_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """The members the internal read adds for this A2A row. Pure."""
    from services.payment_orchestration import a2a_rail_worker as worker

    out: Dict[str, Any] = {"token_requested": worker.token_requested(row)}
    vic = str(row.get("order_id") or "").startswith(worker.VIC_ORDER_PREFIX) or row.get("pending_write") in worker._VIC_WRITES
    if row.get("state") in SHIP_TO_STATES and not vic and not worker.held_for_a_person(row):
        ship_to = worker.checkout_ship_to(row)
        # A value that reads as nothing: the page could not show what the buyer approves. Then it is told of no address at all.
        if ship_to is not None and all(reads_as_something(str(v)) and _can_be_sent(str(v)) for v in ship_to.values()):
            out["ship_to"] = {_NAMES[k]: v for k, v in ship_to.items()}
    return out
