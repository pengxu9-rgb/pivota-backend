"""The one place that builds the hosted reusable-Visa provider. DARK: nothing calls it yet (AgenPaz pages and the
MCP surface come later, each behind its own switch).

    provider(cookie) -> EvonetVIC | None

None unless AGENPAS_VIC_TOKEN_ENABLED=1. With it on, every setting must be valid (the client's origin is pinned
to the runtime: the production host only in production), and the broker's journal key must be set: a bad
setting raises, it never falls back to another transport.
"""
from __future__ import annotations

from db import vic_provider_journal as store
from services.payment_orchestration import evonet_vic_token_client as tokens, vic_broker
from services.payment_orchestration.evonet_vic import EvonetVIC


class HostedConfigError(Exception):
    """Configuration only. Never carries a key or URL."""


def provider(cookie: str) -> EvonetVIC | None:
    client = tokens.from_env()
    if client is None:
        return None
    try:
        store.seal("vop_" + "0" * 32, "https://check.invalid/")
    except store.JournalError:
        raise HostedConfigError(f"{store.KEY_ENV} is missing or malformed") from None
    return EvonetVIC(cookie=cookie, authority=vic_broker.Broker(cookie=cookie, client=client), transport=client)
