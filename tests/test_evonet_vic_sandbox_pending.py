"""Exercise the real transport boundary using an in-process HTTP peer."""
from dataclasses import replace

import pytest

from services.payment_orchestration import evonet_vic_sandbox as sb
from tests.test_evonet_vic import _FIRST, _PENDING, _reply
from tests.test_evonet_vic_sandbox import _IDS, sandbox  # noqa: F401
from tests.test_vic_provider import CREATE


@pytest.mark.parametrize("different_id", [True, False])
async def test_pending_authorization_read_checks_recorded_id_without_new_link(sandbox, monkeypatch, different_id):
    calls, replies = sandbox
    monkeypatch.setenv(sb.REMEDIATION, "1")
    observed = replace(_PENDING, payment_url=None)
    replies.append(_reply(observed))
    lookup = "ptk_different" if different_id else _FIRST.token_id
    poll = sb.SandboxTransport()._observe(CREATE, action="read", lookup_id=lookup, deadline=None, **_IDS)
    if different_id:
        with pytest.raises(sb.Unavailable):
            await poll
    else:
        assert await poll == observed
    assert len(calls) == 1 and calls[0].method == "GET"
    assert calls[0].url.path.endswith("/" + lookup) and not calls[0].content
