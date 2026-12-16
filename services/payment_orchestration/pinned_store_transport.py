"""HTTPS transport shared by the Shop Pay and read-only Storefront clients.

Callers supply only addresses checked by pinned_fetch.resolve_public_addresses.
The address map stays live for the duration of one bounded exchange.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import httpcore
import httpx

from services import pinned_fetch


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Connects a host ONLY to the addresses checked for it (`pins`, host -> addresses): no second lookup."""

    def __init__(self, pins: Dict[str, List[str]]) -> None:
        self._pins = pins
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host: str, port: int, timeout: Optional[float] = None,
                          local_address: Optional[str] = None, socket_options: Any = None) -> Any:
        addresses = self._pins.get(str(host).lower()) or []
        if port != 443 or not addresses:
            raise httpcore.ConnectError("host not pinned")
        failure: Optional[Exception] = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(address, port, timeout=timeout, local_address=local_address,
                                                     socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as err:
                failure = err
        raise failure or httpcore.ConnectError("no address")

    async def connect_unix_socket(self, path: str, timeout: Optional[float] = None,
                                  socket_options: Any = None) -> Any:
        raise httpcore.ConnectError("unix sockets are not used")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PinnedTransport(httpx.AsyncHTTPTransport):
    """httpx's transport over a pool whose every connection goes through `_PinnedBackend`. The URL keeps the
    name, so TLS SNI, the certificate check and the Host header are the name's."""

    def __init__(self, pins: Dict[str, List[str]]) -> None:
        super().__init__(http1=True, http2=False, retries=0, trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=pinned_fetch._ssl_context(), http1=True, http2=False, retries=0, max_connections=2,
            network_backend=_PinnedBackend(pins))
