"""The sandbox guard (config/sandbox_guard.py) and the provision service's own settings.

The provision service boots through ``enforce_sandbox_guard`` (provision_app.py), so its settings must pass the
guard: the switch, two PEM public keys and the owner secret. PEM text is base64, which can by chance contain a
``//x`` at a line start or a ``0x..`` token that the URL and address rules read as a host; the guard therefore
skips the value-text rules for a STRICT PEM public key under exactly the two key settings, and nothing else.
"""

from __future__ import annotations

import secrets

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from config import platform as P
from config import sandbox_guard as G
from tests.sandbox_test_addresses import stand_in_addresses  # noqa: F401 (autouse)
from tests.test_sandbox_guard import GOOD, _PLATFORM_KEYS


@pytest.fixture(autouse=True)
def _clean_platform_env(monkeypatch):
    for key in _PLATFORM_KEYS:
        monkeypatch.delenv(key, raising=False)
    P.reset_platform_state()
    yield
    P.reset_platform_state()


def _pem() -> str:
    return ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")


def _provision_env(**over):
    env = dict(GOOD)
    env.update({
        "K_SERVICE": "provision",
        "SANDBOX_PROVISION_ENABLED": "true",
        "SANDBOX_PROVISION_PUBLIC_KEY_1": _pem(),
        "SANDBOX_PROVISION_PUBLIC_KEY_2": _pem(),
        "SANDBOX_PROVISION_OWNER_SECRET": secrets.token_hex(32),
    })
    env.update(over)
    return env


#: A strict PEM block whose base64 text trips the URL rule (a line starting with //) and the hex-address rule
#: (a 0x token): the shapes a real key's base64 takes by chance about once in four thousand keys.
TRICKY_PEM = ("-----BEGIN PUBLIC KEY-----\n"
              "//evilhost+0x7f000001/AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n"
              "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE==\n"
              "-----END PUBLIC KEY-----\n")


def test_a_sandbox_env_with_the_provision_settings_passes_the_guard():
    env = _provision_env()
    assert G.sandbox_violations(env) == []
    assert G.enforce_sandbox_guard(env) is True


def test_the_switch_is_a_reviewed_flag_and_off_passes_too():
    assert "SANDBOX_PROVISION_ENABLED" in G._FLAGS_ALLOWED_ON
    assert G.sandbox_violations(_provision_env(SANDBOX_PROVISION_ENABLED="false")) == []
    assert G.sandbox_violations(_provision_env(SANDBOX_PROVISION_ENABLED="")) == []


def test_many_real_keys_pass():
    for _ in range(50):
        assert G.sandbox_violations(_provision_env()) == []


@pytest.mark.parametrize("name", ["SANDBOX_PROVISION_PUBLIC_KEY_1", "SANDBOX_PROVISION_PUBLIC_KEY_2"])
def test_a_strict_pem_whose_base64_looks_like_a_url_passes_under_the_key_names(name):
    assert G.sandbox_violations(_provision_env(**{name: TRICKY_PEM})) == []
    assert G.sandbox_violations(_provision_env(**{name: TRICKY_PEM.replace("\n", "\r\n")})) == []


def test_the_same_text_under_any_other_name_is_still_refused():
    rules = [v.setting for v in G.sandbox_violations(_provision_env(SOME_OTHER_PEM=TRICKY_PEM))]
    assert "SOME_OTHER_PEM" in rules


@pytest.mark.parametrize("value", [
    "https://evil.example/key.pem",
    "-----BEGIN PUBLIC KEY-----\nhttps://evil.example/x\n-----END PUBLIC KEY-----",
    "-----BEGIN PUBLIC KEY-----\nMFkw\n-----END PUBLIC KEY-----\nhttps://evil.example/",
    "-----BEGIN PUBLIC KEY-----\nMFkw evil.example\n-----END PUBLIC KEY-----",
    "-----BEGIN PRIVATE KEY-----\n//evilhost\n-----END PRIVATE KEY-----",
    "-----BEGIN PUBLIC KEY-----\n//evilhost/" + "A" * 60 + "\n-----END PUBLIC KEY-----",  # a 71-char line
    "-----BEGIN PUBLIC KEY-----\n" + "//evil.host.example\n" * 3 + "-----END PUBLIC KEY-----",
    "x\n-----BEGIN PUBLIC KEY-----\n//evilhost\n-----END PUBLIC KEY-----",
])
def test_a_value_that_is_not_one_strict_pem_block_is_checked_as_usual(value):
    rules = [v.setting for v in G.sandbox_violations(_provision_env(SANDBOX_PROVISION_PUBLIC_KEY_1=value))]
    assert rules == ["SANDBOX_PROVISION_PUBLIC_KEY_1"]


def test_too_many_body_lines_is_not_strict():
    value = "-----BEGIN PUBLIC KEY-----\n" + "//evilhost\n" * 33 + "-----END PUBLIC KEY-----"
    assert not G._is_strict_pem_public_key("SANDBOX_PROVISION_PUBLIC_KEY_1", value)
    value = "-----BEGIN PUBLIC KEY-----\n" + "//evilhost\n" * 32 + "-----END PUBLIC KEY-----"
    assert G._is_strict_pem_public_key("SANDBOX_PROVISION_PUBLIC_KEY_1", value)


def test_the_owner_secret_is_never_named_by_value():
    secret = secrets.token_hex(32)
    out = str(G.sandbox_violations(_provision_env(SANDBOX_PROVISION_OWNER_SECRET=secret,
                                                   SOME_NEW_FEATURE_ENABLED="1")))
    assert secret not in out


def test_the_refused_lb_digest_setting_and_a_sandbox_reserved_issuer_pass_the_guard():
    """The two settings the provision service's start check needs (routes/sandbox_provision.check_start_settings)
    are ones the guard lets through: digests are 64-hex text, and the sandbox's own issuer is an allowed host."""
    from services import pinned_fetch

    digests = ",".join(pinned_fetch.lb_ip_digest(a) for a in ("192.0.2.1", "198.51.100.7", "203.0.113.9",
                                                               "2001:db8::1"))
    env = _provision_env(SANDBOX_REFUSED_LB_IP_DIGESTS=digests,
                         AGENT_IDENTITY_RESERVED_ISSUERS="https://sandbox.mcp.pivota.cc")
    assert G.sandbox_violations(env) == []
    assert pinned_fetch.refused_lb_ip_digests(env) and len(pinned_fetch.refused_lb_ip_digests(env)) == 4
