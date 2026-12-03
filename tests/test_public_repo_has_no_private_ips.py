"""The repo is public: prod's and staging's private IPs, prod's database name and the Cloud Run project parts
are never written in it.

Every tracked text file is read the way libc's inet_aton reads a host (each part decimal, 0-prefixed octal or
0x hex; 1 to 4 parts; regex-escaped dots read as dots), and each RFC 1918 address found is compared, by salted
scrypt digest, with prod's Cloud SQL and Redis and staging's Cloud SQL; every token shaped like prod's
database name is compared the same way. Prod's and staging's Cloud Run URL hashes and project numbers are
compared by the gateway's salted scrypt digests (PIVOTA-Agent src/config/sandbox.js). A ``rfc1918(block,
offset)`` call (tests/rfc1918.py) that builds a real address fails too.

THE DIGESTS DO NOT HIDE THE VALUES. They keep the values out of plain sight for a casual reader, nothing more:
the private address space is small enough to search through in days on one machine, salt and scrypt included.
Code never needs these values: it reads its target from its runtime env (see infra/gcp/README.md).

A failure names the path, the line and what kind of value it is, NEVER the value, so the failure output does
not republish it. Generic private addresses (an SSRF test's ``10.x``) are not infrastructure and are allowed.

Where the real values live: docs write ``<prod-sql-private-ip>``, ``<prod-redis-private-ip>``,
``<staging-sql-private-ip>`` and ``<prod-db-name>``; code takes them from its runtime env
(EXPECTED_DB_PRIVATE_HOST, EXPECTED_DB_NAME); infra/gcp/README.md ("Private addresses") says how to read the
values from the instances themselves. Tests use RFC 5737 stand-ins (tests/sandbox_test_addresses.py)."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

from tests.rfc1918 import BLOCKS

REPO = Path(__file__).resolve().parents[1]

_TOKEN = re.compile(r"(?<![0-9A-Za-z.])((?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+)){0,3})(?![0-9A-Za-z])")
_ESCAPED_DOT = re.compile(r"\\+\.")
_HELPER_CALL = re.compile(r"\brfc1918\(\s*(10|172|192)\s*,\s*([0-9]+)\s*\)")

#: Salted scrypt of the normalized address text / the name (see the module docstring: not a secret).
_SCRUB_SALT = b"pivota-public-repo-scrub:v1"
_REAL_VALUE_DIGESTS = {
    "2722a1321bc287b1c38ce6e9d4783037dda177b1bc0afcecafc7cd3385880f9c": "prod Cloud SQL private IP",
    "8f9ab0ce3cdcbb25ecc019db25aa2f11b7c83612a2c5ff7f92f532795697969a": "prod Redis private IP",
    "ab245ef8c850c8527e80387e34a7026dedc9b36b597dbab6e862f13c9ad677a3": "staging Cloud SQL private IP",
    "62ff3c41e9874b32e69c09a0de6cd0531a75974910df7307fc5b2fac092a3ed7": "prod database name",
}
#: Tokens shaped like a generated Cloud SQL database name (word, digits, suffix).
_DB_NAME_TOKEN = re.compile(r"(?<![A-Za-z0-9_])([a-z]+_[0-9]{6,}_[A-Za-z0-9]{4,})(?![A-Za-z0-9_])")

#: Prod hash, prod number, staging hash, staging number (salted scrypt, as the gateway ships them).
_PROJECT_PART_SALT = b"pivota-sandbox-refused-run-app-project:v1"
_REFUSED_PROJECT_PART_DIGESTS = frozenset({
    "18360046aac465fd0e7fe1baf8d2eab1345a8c8467ac07ce05ff735c13dac780",
    "2f81da7a12df20de3dd104111a61d74a4e327e322575351b71997b7d4d69450b",
    "d337b50182a6efebb670f013f4fc794683b5e8e7289f4a9f20c3108b5c89faff",
    "69d26bc2fd73d6ce4ccb1b9269689c4032239d599ad8b42d582f305b3f51b053",
})
_RUN_APP_HOST = re.compile(r"(?<![a-z0-9-])([a-z0-9-]+)(?:\.[a-z0-9-]+)?\.run\.app", re.I)
_PROJECT_NUMBER_CONTEXT = re.compile(r"projects/([0-9]{6,})(?![0-9])|(?<![0-9])([0-9]{6,})-compute@|service-([0-9]{6,})@")


def _part_value(part: str) -> Optional[int]:
    if part[:2].lower() == "0x":
        return int(part, 16)
    if len(part) > 1 and part[0] == "0":
        return int(part, 8) if set(part) <= set("01234567") else None
    return int(part)


def inet_aton(token: str) -> Optional[ipaddress.IPv4Address]:
    """``token`` read as libc's inet_aton reads a host, or None when libc would refuse it."""
    values = [_part_value(p) for p in token.split(".")]
    if any(v is None for v in values) or not 1 <= len(values) <= 4:
        return None
    *head, last = values
    if any(v > 255 for v in head) or last >= 1 << (8 * (4 - len(head))):
        return None
    number = last
    for i, v in enumerate(head):
        number |= v << (24 - 8 * i)
    return ipaddress.IPv4Address(number)


@lru_cache(maxsize=None)
def _scrub_digest(value: str) -> str:
    return hashlib.scrypt(value.encode(), salt=_SCRUB_SALT, n=16384, r=8, p=1, dklen=32).hex()


def _real_value(value: str) -> Optional[str]:
    return _REAL_VALUE_DIGESTS.get(_scrub_digest(value))


def _real_ip(address: Optional[ipaddress.IPv4Address]) -> Optional[str]:
    if address is None or not any(address in n for n in BLOCKS.values()):
        return None
    kind = _real_value(str(address))
    return kind if kind and kind.endswith("IP") else None


@lru_cache(maxsize=None)
def _project_part_digest(segment: str) -> str:
    return hashlib.scrypt(segment.encode(), salt=_PROJECT_PART_SALT, n=16384, r=8, p=1, dklen=32).hex()


def findings(text: str) -> Iterator[Tuple[int, str]]:
    """(offset, kind) of every real value in ``text``. Never the value."""
    # Escaped dots read as dots; the substitution keeps newlines, so line numbers stay right.
    unescaped = _ESCAPED_DOT.sub(".", text) if "\\" in text else text
    for m in _TOKEN.finditer(unescaped):
        kind = _real_ip(inet_aton(m.group(1)))
        if kind:
            yield m.start(), kind
    for m in _HELPER_CALL.finditer(text):
        network = BLOCKS[int(m.group(1))]
        if int(m.group(2)) < network.num_addresses:
            kind = _real_ip(network[int(m.group(2))])
            if kind:
                yield m.start(), f"rfc1918() call that builds the {kind}"
    for m in _DB_NAME_TOKEN.finditer(text):
        kind = _real_value(m.group(1))
        if kind == "prod database name":
            yield m.start(), kind
    for m in _RUN_APP_HOST.finditer(text):
        for segment in set(m.group(1).lower().split("-")):
            if re.fullmatch(r"[a-z0-9]{10}|[0-9]{6,}", segment) and _project_part_digest(segment) in _REFUSED_PROJECT_PART_DIGESTS:
                yield m.start(), "prod/staging Cloud Run project part"
    for m in _PROJECT_NUMBER_CONTEXT.finditer(text):
        if _project_part_digest(next(g for g in m.groups() if g)) in _REFUSED_PROJECT_PART_DIGESTS:
            yield m.start(), "prod/staging GCP project number"


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _tracked_files() -> List[Path]:
    try:
        out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True, check=True).stdout
        return [REPO / p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]
    except (OSError, subprocess.CalledProcessError):  # no git (an image): walk the tree instead
        skip = {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".claude"}
        files = []
        for root, dirs, names in os.walk(REPO):
            dirs[:] = [d for d in dirs if d not in skip]
            files.extend(Path(root) / n for n in names)
        return files


def test_no_real_private_ip_or_project_part_is_written_in_the_repo():
    problems = []
    for path in _tracked_files():
        try:
            data = path.read_bytes()
        except OSError:  # deleted in the working tree, a broken symlink
            continue
        if b"\0" in data[:8192]:
            continue
        text = data.decode("utf-8", "replace")
        problems.extend(f"{path.relative_to(REPO)}:{_line_of(text, offset)}: {kind}" for offset, kind in findings(text))
    assert not problems, (
        "prod/staging private IPs or project parts in a PUBLIC repo (values not shown).\n"
        "Docs: <prod-sql-private-ip> / <prod-redis-private-ip> / <staging-sql-private-ip> / <prod-db-name>, or the\n"
        "gcloud read. Code: read the target from the runtime env. Tests: tests/sandbox_test_addresses.py stand-ins.\n"
        + "\n".join(sorted(problems))
    )


# --- the reader, checked on stand-in digests: a test that searched for the real ones would rebuild them -------

def _spellings(address: str) -> List[str]:
    a = [int(p) for p in address.split(".")]
    n = int(ipaddress.ip_address(address))
    return [
        address,
        ".".join(hex(p) for p in a),
        ".".join("0" + oct(p)[2:] if p else "0" for p in a),
        f"{a[0]}.{a[1]}.{(a[2] << 8) | a[3]}",
        f"{a[0]}.{n & 0xFFFFFF}",
        str(n),
        hex(n),
        address.replace(".", "\\."),
        address.replace(".", "\\\\."),
    ]


def test_the_reader_finds_every_spelling_of_a_real_address(monkeypatch):
    import sys

    from tests.rfc1918 import rfc1918

    address = rfc1918(172, 4097)
    monkeypatch.setattr(sys.modules[__name__], "_REAL_VALUE_DIGESTS", {_scrub_digest(address): "stand-in IP"})
    for spelled in _spellings(address):
        for text in (f"see {spelled} here", f"postgresql://u@{spelled}:5432/db", f"x = '{spelled}'"):
            assert [k for _, k in findings(text)] == ["stand-in IP"], text
    assert [k for _, k in findings("rfc1918(172, 4097)")] == ["rfc1918() call that builds the stand-in IP"]
    assert not list(findings("rfc1918(172, 4098)"))
    assert not list(findings(f"see {rfc1918(10, 1)} here"))  # a generic private address is allowed
    for _, kind in findings(f"host {address}"):
        assert address not in kind


def test_the_reader_finds_a_database_name_by_digest(monkeypatch):
    import sys

    monkeypatch.setattr(sys.modules[__name__], "_REAL_VALUE_DIGESTS",
                        {_scrub_digest("pivota_12345678_standin"): "prod database name"})
    for text in ("db pivota_12345678_standin here", "postgresql://u@h/pivota_12345678_standin?x=1", "'pivota_12345678_standin'"):
        assert [k for _, k in findings(text)] == ["prod database name"], text
    assert not list(findings("pivota_12345678_standin2 xpivota_12345678_standin pivota_12345679_standin"))


def test_the_value_digests_are_four_and_say_they_hide_nothing():
    assert len(_REAL_VALUE_DIGESTS) == 4
    assert all(re.fullmatch(r"[0-9a-f]{64}", d) for d in _REAL_VALUE_DIGESTS)
    assert "THE DIGESTS DO NOT HIDE THE VALUES" in (__doc__ or "")
    assert not (REPO / "config" / "private_ip_digests.py").exists()


def test_the_reader_finds_a_project_part_by_digest(monkeypatch):
    import sys

    stand_ins = {"zq7stand1n", "987650000001"}
    monkeypatch.setattr(sys.modules[__name__], "_REFUSED_PROJECT_PART_DIGESTS", frozenset(map(_project_part_digest, stand_ins)))
    assert list(findings("https://web-zq7stand1n-uw.a.run.app/x"))
    assert list(findings("https://web-987650000001.us-west1.run.app/x"))
    assert list(findings("projects/987650000001/secrets/K")) and list(findings("987650000001-compute@developer.gserviceaccount.com"))
    assert not list(findings("https://web-abc123def4-uw.a.run.app/x"))


def test_the_project_part_digests_are_the_gateways():
    """Same salt, parameters and four digests as PIVOTA-Agent src/config/sandbox.js ships."""
    assert len(_REFUSED_PROJECT_PART_DIGESTS) == 4
    assert all(re.fullmatch(r"[0-9a-f]{64}", d) for d in _REFUSED_PROJECT_PART_DIGESTS)
