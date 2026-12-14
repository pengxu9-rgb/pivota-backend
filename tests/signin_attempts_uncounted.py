"""For tests that put a fake in place of the database: sign-in attempts are not counted. Passwords are still compared.

    from signin_attempts_uncounted import signin_attempts_uncounted  # noqa: F401
    pytestmark = pytest.mark.usefixtures("signin_attempts_uncounted")

The counting itself is tested in test_password_signin_limit.py, against real databases.
"""

from __future__ import annotations

import pytest

import services.signin_attempt_limit as limit


@pytest.fixture
def signin_attempts_uncounted(monkeypatch):
    async def take(_kind, *, account, address):
        return 0

    async def nothing(*_a, **_k):
        return None

    monkeypatch.setattr(limit, "take_attempt", take)
    for name in ("attempt_succeeded", "_reached", "clear_account"):
        monkeypatch.setattr(limit, name, nothing)
