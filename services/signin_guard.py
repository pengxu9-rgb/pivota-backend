"""The portal sign-in routes, behind the shared attempt limit: 429, 503, or what the route itself answers."""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Optional

from fastapi import HTTPException, Request, status

from services import signin_attempt_limit as limit
from utils.edge_client_ip import edge_client_ip
from utils.logger import logger as operator_logger
from utils.password_check import bcrypt_check, encodable

logger = logging.getLogger("signin_guard")

#: Constant text, no email, no address: an alert keys on it. The "pivota" logger reaches prod's logs.
TOTAL_LIMIT_LINE = "accounts_password_total_limit_refused"


def too_many() -> HTTPException:
    return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many attempts. Please try again later.")


def unavailable() -> HTTPException:
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE, detail="Temporarily unavailable. Please retry shortly.",
        headers={"Retry-After": "2"})


def unencodable() -> HTTPException:
    return HTTPException(
        status.HTTP_400_BAD_REQUEST, detail="The password contains characters that cannot be used.")


async def sign_in_guarded(
    request: Request, *, account: str, password: str, sign_in: Callable[[limit.Attempt], Awaitable[Any]],
) -> Any:
    """Run `sign_in` as one counted attempt on `account`, as it was typed and normalised by the route.

    `sign_in` is given the attempt and calls limit.proven() where its comparison succeeds. Returning proves it too.
    Everything else, whatever it answers, stays counted.
    """
    if not encodable(password):
        raise unencodable()
    try:
        async with limit.guard(limit.STAFF, account=account, address=edge_client_ip(request)) as attempt:
            answer = await sign_in(attempt)
            limit.proven(attempt)
            return answer
    except HTTPException:
        raise
    except limit.TooManyAttempts as exc:
        if exc.limit == "total":
            operator_logger.warning(TOTAL_LIMIT_LINE)
        raise too_many()
    except limit.Busy:
        raise unavailable()
    except Exception as exc:
        logger.warning("sign-in refused: error_type=%s", type(exc).__name__)
        raise unavailable()


async def compare_counted(
    *, account: str, address: str, password: str, stored: Optional[str],
    verify: Optional[Callable[[str, str], bool]] = None,
) -> bool:
    """One comparison of a counted attempt, for a route where it is a small part of the work: nothing else is guarded."""
    try:
        async with limit.guard(limit.STAFF, account=account, address=address) as attempt:
            if await bcrypt_check(password, stored, verify):
                limit.proven(attempt)
            return attempt.right
    except limit.TooManyAttempts as exc:
        if exc.limit == "total":
            operator_logger.warning(TOTAL_LIMIT_LINE)
        raise too_many()
    except limit.Busy:
        raise unavailable()
    except Exception as exc:
        logger.warning("comparison refused: error_type=%s", type(exc).__name__)
        raise unavailable()
