"""Private (RFC 1918) addresses for tests, built at run time.

A test that needs a private address standing in for prod's or staging's (a guard that must still see a
private host) asks for one here: ``rfc1918(10, 5)`` is the host at offset 5 of the 10/8 block,
``rfc1918(172, 1)`` of 172.16/12, ``rfc1918(192, 257)`` of 192.168/16.

Prod's and staging's real addresses are never spelled in the repo: code reads its target from the runtime
env and tests use stand-ins. tests/test_public_repo_has_no_private_ips.py
evaluates every ``rfc1918(...)`` call it finds and fails if one builds a real address."""

from __future__ import annotations

import ipaddress

#: The three RFC 1918 blocks, from their numbers (no address literal in this file).
BLOCKS = {
    10: ipaddress.ip_network((10 << 24, 8)),
    172: ipaddress.ip_network(((172 << 24) | (16 << 16), 12)),
    192: ipaddress.ip_network(((192 << 24) | (168 << 16), 16)),
}


def rfc1918(block: int, offset: int) -> str:
    """The address ``offset`` hosts into RFC 1918 block ``block`` (10, 172 or 192), as text."""
    network = BLOCKS[block]
    if not 0 <= offset < network.num_addresses:
        raise ValueError(f"offset {offset} is outside the {block} block")
    return str(network[offset])
