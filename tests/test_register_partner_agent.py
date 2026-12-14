"""scripts/sandbox/register_partner_agent.py: where it may run, which ids and secrets it accepts, and
the order of its checks (no database here; tests/test_register_partner_agent_postgres.py writes)."""

from __future__ import annotations

import os

import pytest

from scripts.sandbox import register_partner_agent as P
from tests.test_sandbox_guard import GOOD, _clean_platform_env  # noqa: F401 (autouse fixture)
from tests.sandbox_test_addresses import stand_in_addresses  # noqa: F401 (autouse: hashed addresses -> RFC 5737 stand-ins)

SANDBOX_DB = "postgresql://pivota:pw@198.51.100.5:5432/pivota"
AGENT = "agent_0123456789abcdef"
SECRET = "SANDBOX_PARTNER_KEY_" + AGENT
GATEWAY_AGENT = "agent_388a63cd97b4fb54"


def _env(**changes):
    env = dict(GOOD, DATABASE_URL=SANDBOX_DB, CLOUD_RUN_JOB="register-partner-agent",
               ISSUING_AGENT_EXCLUDED_AGENT_IDS=GATEWAY_AGENT, ISSUING_ASSERTION_VOUCHER_AGENT_IDS=GATEWAY_AGENT)
    env.pop("K_SERVICE", None)
    env.pop("K_REVISION", None)
    for key, value in changes.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


class FakeStore:
    def __init__(self, labels=None, versions=0, version_name="projects/1/secrets/s/versions/1"):
        self._labels = {"env": "sandbox", "origin": "minted-in-sandbox"} if labels is None else labels
        self.versions, self.version_name, self.calls = versions, version_name, []

    def labels(self, secret):
        self.calls.append(("labels", secret))
        return self._labels

    def version_count(self, secret):
        self.calls.append(("version_count", secret))
        return self.versions

    def add_version(self, secret, payload):
        self.calls.append(("add_version", secret))
        self.added = payload
        return self.version_name


def _only(monkeypatch, env):
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def _no_db(_dsn):
    raise AssertionError("connected to a database")


@pytest.mark.parametrize("agent_id", [AGENT, "agent_ffffffffffffffff"])
def test_a_fresh_partner_id_passes(agent_id):
    P.check_partner_id(agent_id, _env())


@pytest.mark.parametrize("agent_id", ["agent_0123", "agent_0123456789ABCDEF", "agent_0123456789abcdef0",
                                      "robot", "", "agent_0123456789abcdeg", " agent_0123456789abcdef"])
def test_the_id_must_be_agent_and_16_hex(agent_id):
    with pytest.raises(P.Refused, match="agent_<16 hex>"):
        P.check_partner_id(agent_id, _env())


@pytest.mark.parametrize("name", P.NEVER_LISTS)
def test_an_id_on_the_pilot_voucher_or_gateway_lists_is_refused(name):
    with pytest.raises(P.Refused, match=name):
        P.check_partner_id(AGENT, _env(**{name: "agent_other, %s" % AGENT}))


def test_the_never_lists_are_exactly_the_rail_pilot_and_both_service_lists():
    assert set(P.NEVER_LISTS) == {"A2A_RAIL_PILOT_AGENT_IDS", "ISSUING_AGENT_EXCLUDED_AGENT_IDS",
                                  "ISSUING_ASSERTION_VOUCHER_AGENT_IDS"}


@pytest.mark.parametrize("secret", ["SANDBOX_PARTNER_KEY_agent_ffffffffffffffff", "SANDBOX_PARTNER_KEY_" + AGENT + "x",
                                    "PIVOTA_API_KEY", "sandbox_partner_key_" + AGENT, ""])
def test_the_secret_must_be_named_for_the_agent(secret):
    with pytest.raises(P.Refused, match="--secret"):
        P.check_secret_name(AGENT, secret)


def test_the_right_secret_name_passes():
    P.check_secret_name(AGENT, SECRET)


def test_a_missing_secret_is_refused():
    store = FakeStore()
    store._labels = None
    with pytest.raises(P.Refused, match="does not exist"):
        P.check_secret(store, SECRET)


@pytest.mark.parametrize("labels", [{}, {"env": "sandbox"}, {"origin": "minted-in-sandbox"},
                                    {"env": "prod", "origin": "minted-in-sandbox"},
                                    {"env": "sandbox", "origin": "reap-sandbox"}])
def test_a_secret_without_both_labels_is_refused(labels):
    with pytest.raises(P.Refused, match="labels"):
        P.check_secret(FakeStore(labels=labels), SECRET)


@pytest.mark.parametrize("versions", [1, 2])
def test_a_secret_that_already_holds_a_version_is_refused(versions):
    with pytest.raises(P.Refused, match="already holds a version"):
        P.check_secret(FakeStore(versions=versions), SECRET)


def test_an_empty_labelled_secret_passes():
    P.check_secret(FakeStore(labels={"env": "sandbox", "origin": "minted-in-sandbox", "extra": "x"}), SECRET)


def test_minted_keys_are_ak_test_64_hex_and_differ():
    keys = {P.mint_key() for _ in range(50)}
    assert len(keys) == 50 and all(P._TEST_KEY_RE.match(k) for k in keys)


def _main(monkeypatch, env, argv, store=None):
    _only(monkeypatch, env)
    return P.main(argv, store=store or FakeStore(), connect=_no_db)


def test_main_refuses_outside_the_sandbox_before_touching_the_secret(monkeypatch, capsys):
    store = FakeStore()
    assert _main(monkeypatch, _env(PIVOTA_ENV="staging"),
                 ["--agent-id", AGENT, "--secret", SECRET, "--agent-name", "Partner"], store) == 2
    assert "only in the sandbox" in capsys.readouterr().err and store.calls == []


def test_main_refuses_a_listed_id_before_touching_the_secret(monkeypatch, capsys):
    store = FakeStore()
    assert _main(monkeypatch, _env(A2A_RAIL_PILOT_AGENT_IDS=AGENT),
                 ["--agent-id", AGENT, "--secret", SECRET, "--agent-name", "Partner"], store) == 2
    assert "A2A_RAIL_PILOT_AGENT_IDS" in capsys.readouterr().err and store.calls == []


def test_main_refuses_a_mismatched_secret_before_touching_it(monkeypatch, capsys):
    store = FakeStore()
    assert _main(monkeypatch, _env(), ["--agent-id", AGENT, "--secret", "SANDBOX_PARTNER_KEY_agent_ffffffffffffffff",
                                       "--agent-name", "Partner"], store) == 2
    assert "--secret" in capsys.readouterr().err and store.calls == []


def test_main_refuses_a_used_secret_before_connecting(monkeypatch, capsys):
    assert _main(monkeypatch, _env(), ["--agent-id", AGENT, "--secret", SECRET, "--agent-name", "Partner"],
                 FakeStore(versions=1)) == 2
    assert "already holds a version" in capsys.readouterr().err


@pytest.mark.parametrize("argv,match", [
    (["--agent-id", AGENT, "--agent-name", "Partner"], "needs --secret and --agent-name"),
    (["--agent-id", AGENT, "--secret", SECRET], "needs --secret and --agent-name"),
    (["--agent-id", AGENT, "--secret", SECRET, "--agent-name", "P", "--issuer", "https://id.example"], "--issuer-only"),
    (["--agent-id", AGENT, "--secret", SECRET, "--agent-name", "P", "--jwks-url", "https://id.example/j"], "--issuer-only"),
    (["--agent-id", AGENT, "--issuer-only", "--secret", SECRET, "--issuer", "https://id.example"], "takes no --secret"),
    (["--agent-id", AGENT, "--issuer-only", "--agent-name", "P", "--issuer", "https://id.example"], "takes no --secret"),
])
def test_main_refuses_mixed_or_missing_arguments(monkeypatch, capsys, argv, match):
    store = FakeStore()
    assert _main(monkeypatch, _env(), argv, store) == 2
    assert match in capsys.readouterr().err and not any(c[0] == "add_version" for c in store.calls)
