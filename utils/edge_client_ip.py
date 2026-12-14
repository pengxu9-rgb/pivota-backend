"""The client address our own load balancer saw, for limits.

Outside requests reach `web` through an external Application Load Balancer, which appends two entries to
X-Forwarded-For: the address it saw and its own. So the address is the second entry from the right. The gateway behind
the same load balancer reads it the same way (PIVOTA-Agent, src/guardrails/gatewayGuardrails.js, clientIpFromRequest).
By configuration the public host is served by the same load balancer, with the same settings, as the hosts where the
gateway measured that exactly two entries are appended; it has not been measured on this service.

request.client is not used when the header is there. A chain of fewer than two entries, or one whose chosen entry is
not an address, is "unknown", one bucket for all of them. Only a request without the header is keyed on its peer.

The web apps reach the sign-in routes through their own servers, so their users share an address.

An IPv6 address is cut to its /64, the block one customer is given. At most 45 characters.
"""

from __future__ import annotations

import ipaddress
from typing import Any, Optional

TRUSTED_HOPS = 2
UNKNOWN = "unknown"


def _bucket(value: Optional[str]) -> Optional[str]:
    try:
        address = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None
    address = getattr(address, "ipv4_mapped", None) or address
    if address.version == 6:
        return str(ipaddress.ip_network((int(address), 64), strict=False).network_address)
    return str(address)


def edge_client_ip(request: Any) -> str:
    lines = request.headers.getlist("x-forwarded-for")
    if not lines:
        client = getattr(request, "client", None)
        return _bucket(getattr(client, "host", None)) or UNKNOWN
    # Starlette gives one value per header line; the load balancer appends to the last.
    parts = [p.strip() for line in lines for p in line.split(",") if p.strip()]
    return (_bucket(parts[-TRUSTED_HOPS]) if len(parts) >= TRUSTED_HOPS else None) or UNKNOWN
