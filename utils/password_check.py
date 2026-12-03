"""Compare a password off the event loop, with the same work whether or not there is a hash to compare with.

bcrypt runs in a pool of its own, and a request needs a slot first: at most MAX_CHECKS in the process, and at most
MAX_CHECKS_PER_ADDRESS for one address, first come first served. A request that gets none in SLOT_WAIT_SECONDS is
refused before anything is looked up. People behind one web app's server share an address and so its slots.
"""

from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import AsyncIterator, Callable, Deque, Dict, Optional, Tuple

from utils.auth import hash_password, verify_password

#: A hash of a random password nobody has, at gensalt()'s cost: what is compared when there is no stored hash. A
#: stored hash of another cost takes another time; new hashes all have this one.
DUMMY_HASH = "$2b$12$gZjqsDYwWd642O220CB/4OFLy3Vw6gD5i1I2lPgu5HWRE/b1gVjPG"

MAX_CHECKS = 8
MAX_CHECKS_PER_ADDRESS = 4
SLOT_WAIT_SECONDS = 5.0
_pool = ThreadPoolExecutor(max_workers=MAX_CHECKS, thread_name_prefix="password-check")
_running: Dict[str, int] = {}
_waiting: Deque[Tuple[str, "asyncio.Future[None]"]] = deque()


class Busy(Exception):
    """No slot for a password check in time."""


def _hand_out() -> None:
    """Give the free slots to those waiting, first come first served; one whose address is full lets the next by."""
    for entry in list(_waiting):
        address, granted = entry
        if sum(_running.values()) >= MAX_CHECKS:
            return
        if _running.get(address, 0) < MAX_CHECKS_PER_ADDRESS:
            _waiting.remove(entry)
            _running[address] = _running.get(address, 0) + 1
            granted.set_result(None)


def _give_back(address: str) -> None:
    _running[address] -= 1
    if not _running[address]:
        del _running[address]
    _hand_out()


@asynccontextmanager
async def password_slot(address: str) -> AsyncIterator[None]:
    granted: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
    entry = (address, granted)
    _waiting.append(entry)
    _hand_out()
    try:
        # asyncio.wait, not wait_for: it never cancels `granted`, so a slot handed out is always seen here.
        await asyncio.wait({granted}, timeout=SLOT_WAIT_SECONDS)
        if not granted.done():
            raise Busy
        yield
    finally:
        if granted.done():
            _give_back(address)
        else:
            _waiting.remove(entry)


async def bcrypt_check(
    password: str, stored: Optional[str], verify: Optional[Callable[[str, str], bool]] = None,
) -> bool:
    """True when `stored` is a hash of `password`. Always one bcrypt; without a stored hash always False."""
    right = await asyncio.get_running_loop().run_in_executor(
        _pool, verify or verify_password, password, stored or DUMMY_HASH)
    return bool(right and stored)


def encodable(*passwords: Optional[str]) -> bool:
    """False for text that has no UTF-8 form (a lone surrogate): refused by every route before anything is counted."""
    try:
        for password in passwords:
            (password or "").encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


async def hash_in_thread(password: str) -> str:
    return await asyncio.get_running_loop().run_in_executor(_pool, hash_password, password)
