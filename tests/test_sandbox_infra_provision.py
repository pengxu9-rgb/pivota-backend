"""The sandbox `provision` service's infra (portal -> sandbox provisioning, rollout step 4).

infra/gcp/sandbox/: env/provision.yaml + secrets/provision.list (check_profile.py R18), the deploy's provision
shape, command and health probe, the bootstrap's service account / secrets / grants, sql/provision_role.sql, the
load balancer's /_provision/* path behind a Cloud Armor allowlist, and verify_checks.py's provision checks.
Nothing here reaches a cloud: every gcloud is a local fake that records its argv.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

ROOT = Path(__file__).resolve().parents[1]
SANDBOX = ROOT / "infra" / "gcp" / "sandbox"
sys.path.insert(0, str(SANDBOX))
import check_profile  # noqa: E402
import verify_checks as vc  # noqa: E402

from config import platform as P  # noqa: E402
from config import sandbox_guard as G  # noqa: E402
from services import sandbox_provision_contract as contract  # noqa: E402
from tests.sandbox_test_addresses import stand_in_addresses  # noqa: E402,F401 (autouse)
from tests.test_sandbox_guard import GOOD, _PLATFORM_KEYS  # noqa: E402

WEB_URL = "https://web-123456789012.us-west1.run.app"
PROJECT, PN = "pivota-sandbox", "123456789012"
GW_HOST, AP_HOST = "sandbox.mcp.pivota.cc", "sandbox.agenpaz.com"
#: An arbitrary globally routable /32, computed so no address literal is written here. It is nobody's egress:
#: the allowlist's validator refuses every documentation, private and reserved range, so a passing value must
#: be a public one.
ALLOWED_IP = str(ipaddress.IPv4Address((11 << 24) | (7 << 16) | (7 << 8) | 7))
ALLOWED_RANGE = ALLOWED_IP + "/32"


def _private_test_ranges():
    block = ipaddress.ip_network((10 << 24, 8))
    return next(block.subnets(new_prefix=24)), list(block.subnets(new_prefix=20))[1]


def _local_config_text(ranges: str | None = ALLOWED_RANGE) -> str:
    subnet, psa = _private_test_ranges()
    text = f"SUBNET_RANGE={subnet}\nPSA_RANGE_START={psa.network_address}\n"
    if ranges is not None:
        text += f"PROVISION_ALLOWED_SOURCE_RANGES={ranges}\n"
    return text


@pytest.fixture(autouse=True, scope="module")
def _sandbox_local_config(tmp_path_factory):
    path = tmp_path_factory.mktemp("sbxcfg") / "config.local.sh"
    path.write_text(_local_config_text())
    old = os.environ.get("SANDBOX_LOCAL_CONFIG")
    os.environ["SANDBOX_LOCAL_CONFIG"] = str(path)
    yield path
    if old is None:
        os.environ.pop("SANDBOX_LOCAL_CONFIG", None)
    else:
        os.environ["SANDBOX_LOCAL_CONFIG"] = old


@pytest.fixture(autouse=True)
def _clean_platform_env(monkeypatch):
    for key in _PLATFORM_KEYS:
        monkeypatch.delenv(key, raising=False)
    P.reset_platform_state()
    yield
    P.reset_platform_state()


def _pem(curve=ec.SECP256R1()) -> str:
    return ec.generate_private_key(curve).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")


def _block(key: str, pem: str, indent: str = "  ") -> str:
    return f"{key}: |\n" + "".join(f"{indent}{line}\n" for line in pem.strip().split("\n"))


def _digests(n: int = 2) -> str:
    return ",".join(secrets.token_hex(32) for _ in range(n))


def _unfilled(text: str) -> str:
    """The committed provision.yaml as it shipped before rollout step 5: slot 1's PEM block and the digest list put
    back as their placeholders. The placeholder rules (R11/R18) are tested on this, so they stay covered after the
    committed profile filled them."""
    out, lines, i = [], text.split("\n"), 0
    while i < len(lines):
        line = lines[i]
        if line == "SANDBOX_PROVISION_PUBLIC_KEY_1: |":
            out.append('SANDBOX_PROVISION_PUBLIC_KEY_1: "@@UNFILLED_PROVISION_PUBLIC_KEY_1@@"')
            i += 1
            while i < len(lines) and lines[i].startswith("  "):
                i += 1
            continue
        if line.startswith("SANDBOX_REFUSED_LB_IP_DIGESTS:"):
            line = 'SANDBOX_REFUSED_LB_IP_DIGESTS: "@@UNFILLED_REFUSED_LB_IP_DIGESTS@@"'
        out.append(line)
        i += 1
    return "\n".join(out)


def _copy_tree(tmp_path: Path) -> tuple[Path, Path]:
    """A copy of env/ and secrets/ with provision.yaml unfilled (see :func:`_unfilled`)."""
    env_dir, sec_dir = tmp_path / "env", tmp_path / "secrets"
    shutil.copytree(SANDBOX / "env", env_dir)
    shutil.copytree(SANDBOX / "secrets", sec_dir)
    prov = env_dir / "provision.yaml"
    unfilled = _unfilled(prov.read_text())
    assert "@@UNFILLED_PROVISION_PUBLIC_KEY_1@@" in unfilled and "@@UNFILLED_REFUSED_LB_IP_DIGESTS@@" in unfilled
    prov.write_text(unfilled)
    return env_dir, sec_dir


def _replace_line(path: Path, key: str, new: str) -> None:
    lines = path.read_text().split("\n")
    idx = [i for i, l in enumerate(lines) if l.startswith(f"{key}:")]
    assert len(idx) == 1, key
    lines[idx[0]] = new.rstrip("\n")
    path.write_text("\n".join(lines))


def _fill(env_dir: Path, pem: str | None = None, digests: str | None = None) -> str:
    pem = pem or _pem()
    _replace_line(env_dir / "provision.yaml", "SANDBOX_PROVISION_PUBLIC_KEY_1", _block("SANDBOX_PROVISION_PUBLIC_KEY_1", pem))
    _replace_line(env_dir / "provision.yaml", "SANDBOX_REFUSED_LB_IP_DIGESTS",
                  f'SANDBOX_REFUSED_LB_IP_DIGESTS: "{digests or _digests()}"')
    return pem


def _render(tmp_path: Path, env_dir: Path = SANDBOX / "env", sec_dir: Path = SANDBOX / "secrets",
            enabled: str | None = None) -> tuple[int, Path]:
    out = tmp_path / "out"
    argv = ["--env-dir", str(env_dir), "--secrets-dir", str(sec_dir), "--render", str(out), "--web-url", WEB_URL,
            "--gateway-host", GW_HOST, "--agenpaz-host", AP_HOST, "--sandbox-project", PROJECT]
    if enabled is not None:
        argv += ["--provision-enabled", enabled]
    return check_profile.main(argv), out


def _r18(env_dir: Path, sec_dir: Path) -> list[str]:
    return [p for p in check_profile.check_all(env_dir, sec_dir) if p.startswith(("R18", "R10", "R11"))]


# ------------------------------------------------------------------- the profile and its render

def test_the_committed_provision_profile_is_on_with_one_pinned_key_and_the_digests(tmp_path, capsys):
    """Rollout step 5: config.sh turns the switch on, and the committed profile carries production's one KMS public
    key (slot 1, slot 2 empty) and the refused load-balancer digests. It renders the way deploy_sandbox.sh renders
    it (the switch from config.sh) and passes."""
    assert check_profile.check_all(SANDBOX / "env", SANDBOX / "secrets") == []
    text = (SANDBOX / "env" / "provision.yaml").read_text()
    assert "@@UNFILLED_" not in "\n".join(l for l in text.splitlines() if not l.startswith("#"))
    rc, out = _render(tmp_path, enabled="true")
    assert rc == 0, capsys.readouterr().out
    env = yaml.safe_load((out / "provision.yaml").read_text())
    assert env["SANDBOX_PROVISION_ENABLED"] == "true"
    assert len(contract.load_public_keys([env["SANDBOX_PROVISION_PUBLIC_KEY_1"], env["SANDBOX_PROVISION_PUBLIC_KEY_2"]])) == 1
    assert env["SANDBOX_PROVISION_PUBLIC_KEY_2"] == ""
    digests = env["SANDBOX_REFUSED_LB_IP_DIGESTS"].split(",")
    assert len(digests) == len(set(digests)) >= 1 and all(re.fullmatch(r"[0-9a-f]{64}", d) for d in digests)
    assert G.sandbox_violations(_guard_env(env)) == []


def test_the_profile_before_step_5_renders_dark(tmp_path, capsys):
    env_dir, sec_dir = _copy_tree(tmp_path)
    assert check_profile.check_all(env_dir, sec_dir) == []
    rc, out = _render(tmp_path, env_dir, sec_dir)
    assert rc == 0, capsys.readouterr()
    env = yaml.safe_load((out / "provision.yaml").read_text())
    assert env["SANDBOX_PROVISION_ENABLED"] == "false"
    # the two placeholders render EMPTY while the switch is off; nothing of the token is left
    assert env["SANDBOX_PROVISION_PUBLIC_KEY_1"] == "" and env["SANDBOX_REFUSED_LB_IP_DIGESTS"] == ""
    assert env["SANDBOX_PROVISION_PUBLIC_KEY_2"] == ""
    assert "@@" not in "\n".join(l for l in (out / "provision.yaml").read_text().splitlines() if not l.startswith("#"))
    assert env["GOOGLE_CLOUD_PROJECT"] == PROJECT and env["PIVOTA_ENV"] == "sandbox"
    assert env["DB_POOL_MIN_SIZE"] == "1" and env["DB_POOL_MAX_SIZE"] == "2"
    assert env["AGENT_IDENTITY_RESERVED_ISSUERS"] == f"https://{GW_HOST},https://{AP_HOST}"


@pytest.mark.parametrize("override", ["false", "true", ""])
def test_the_switch_is_rendered_from_config_and_cannot_be_overridden_by_the_environment(override):
    # on since rollout step 5; the environment cannot change what the release tag's config.sh says
    res = subprocess.run(["bash", "-c", f". {SANDBOX / 'config.sh'} && echo \"$SANDBOX_PROVISION_ENABLED\""],
                         env={**os.environ, "SANDBOX_PROVISION_ENABLED": override}, capture_output=True, text=True)
    assert res.returncode == 0 and res.stdout.strip() == "true", res.stderr
    deploy = (SANDBOX / "deploy_sandbox.sh").read_text()
    assert '--provision-enabled "$SANDBOX_PROVISION_ENABLED"' in deploy
    tmpl = check_profile.parse_profile(SANDBOX / "env" / "provision.yaml", [])
    assert tmpl["SANDBOX_PROVISION_ENABLED"] == "@@SANDBOX_PROVISION_ENABLED@@"


def test_switch_on_with_the_placeholders_unfilled_refuses_the_deploy(tmp_path, capsys):
    env_dir, sec_dir = _copy_tree(tmp_path)
    rc, _ = _render(tmp_path, env_dir, sec_dir, enabled="true")
    out = capsys.readouterr().out
    assert rc == 1
    for key, token in (("SANDBOX_PROVISION_PUBLIC_KEY_1", "UNFILLED_PROVISION_PUBLIC_KEY_1"),
                       ("SANDBOX_REFUSED_LB_IP_DIGESTS", "UNFILLED_REFUSED_LB_IP_DIGESTS")):
        assert f"R18 provision.yaml: {key} is still the placeholder @@{token}@@ while SANDBOX_PROVISION_ENABLED is true" in out
        assert f"R11 provision.yaml: {key} still holds @@{token}@@" in out


@pytest.mark.parametrize("fill", ["key", "digests"])
def test_switch_on_with_one_placeholder_filled_still_refuses(tmp_path, capsys, fill):
    env_dir, sec_dir = _copy_tree(tmp_path)
    if fill == "key":
        _replace_line(env_dir / "provision.yaml", "SANDBOX_PROVISION_PUBLIC_KEY_1", _block("SANDBOX_PROVISION_PUBLIC_KEY_1", _pem()))
        left = "SANDBOX_REFUSED_LB_IP_DIGESTS"
    else:
        _replace_line(env_dir / "provision.yaml", "SANDBOX_REFUSED_LB_IP_DIGESTS", f'SANDBOX_REFUSED_LB_IP_DIGESTS: "{_digests()}"')
        left = "SANDBOX_PROVISION_PUBLIC_KEY_1"
    assert check_profile.check_all(env_dir, sec_dir) == []
    rc, _ = _render(tmp_path, env_dir, sec_dir, enabled="true")
    out = capsys.readouterr().out
    assert rc == 1 and f"{left} is still the placeholder" in out, out


def test_switch_on_with_both_filled_renders_the_pem_as_one_block_scalar_value(tmp_path, capsys):
    env_dir, sec_dir = _copy_tree(tmp_path)
    digests = _digests(3)
    pem = _fill(env_dir, digests=digests)
    rc, out = _render(tmp_path, env_dir, sec_dir, enabled="true")
    assert rc == 0, capsys.readouterr().out
    text = (out / "provision.yaml").read_text()
    env = yaml.safe_load(text)                         # what gcloud's --env-vars-file reads
    assert env["SANDBOX_PROVISION_ENABLED"] == "true"
    assert env["SANDBOX_PROVISION_PUBLIC_KEY_1"] == pem.strip() + "\n"
    assert env["SANDBOX_REFUSED_LB_IP_DIGESTS"] == digests
    assert all(isinstance(v, str) for v in env.values()), "every env value must be a YAML string"
    # check_profile's own reading of the block equals YAML's, and the service loads it as its pinned key
    assert check_profile.parse_profile(out / "provision.yaml", []) == env
    keys = contract.load_public_keys([env["SANDBOX_PROVISION_PUBLIC_KEY_1"], env["SANDBOX_PROVISION_PUBLIC_KEY_2"]])
    assert len(keys) == 1
    # the guard's strict-PEM rule (which lets the base64 through its URL rules) accepts the rendered value
    assert G._is_strict_pem_public_key("SANDBOX_PROVISION_PUBLIC_KEY_1", env["SANDBOX_PROVISION_PUBLIC_KEY_1"])


def _guard_env(rendered: dict, **over) -> dict:
    env = {k: v for k, v in rendered.items()}
    env.update({"K_SERVICE": "provision", "K_REVISION": "provision-00001-abc",
                # the two mounts (secrets/provision.list), stand-in values
                "DATABASE_URL": GOOD["DATABASE_URL"], "SANDBOX_PROVISION_OWNER_SECRET": secrets.token_hex(32)})
    env.update(over)
    return env


@pytest.mark.parametrize("enabled", ["false", "true"])
def test_the_rendered_profile_passes_the_backend_sandbox_guard_the_service_runs(tmp_path, capsys, enabled):
    """provision_app's lifespan runs enforce_sandbox_guard over this env: every setting it requires is set."""
    env_dir, sec_dir = _copy_tree(tmp_path)
    if enabled == "true":
        _fill(env_dir)
    rc, out = _render(tmp_path, env_dir, sec_dir, enabled=enabled)
    assert rc == 0, capsys.readouterr().out
    rendered = yaml.safe_load((out / "provision.yaml").read_text())
    assert G.sandbox_violations(_guard_env(rendered)) == []
    # and the guard would refuse it without what the profile sets (the profile is what makes it pass)
    bare = {k: v for k, v in _guard_env(rendered).items() if k not in ("FF_ENABLE_INTERNAL_REFUND", "PUBLIC_API_BASE_URL")}
    assert {v.setting for v in G.sandbox_violations(bare)} >= {"FF_ENABLE_INTERNAL_REFUND"}


def test_many_real_keys_pass_the_profile_check(tmp_path):
    for i in range(40):
        env_dir, sec_dir = _copy_tree(tmp_path / str(i))
        _fill(env_dir)
        assert _r18(env_dir, sec_dir) == []


@pytest.mark.parametrize("pem,why", [
    (lambda: _pem(ec.SECP384R1()), "not an EC P-256 public key"),
    (lambda: rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode(), "not an EC P-256 public key"),
    (lambda: ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode(), "R10"),
    (lambda: _pem().replace("-----END PUBLIC KEY-----", "-----END PUBLIC KEY-----\n-----BEGIN PUBLIC KEY-----\n"
                            + _pem().split("\n")[1] + "\n-----END PUBLIC KEY-----"), "not one PEM PUBLIC KEY block"),
])
def test_a_key_that_is_not_one_p256_public_key_is_refused(tmp_path, pem, why):
    env_dir, sec_dir = _copy_tree(tmp_path)
    _replace_line(env_dir / "provision.yaml", "SANDBOX_PROVISION_PUBLIC_KEY_1", _block("SANDBOX_PROVISION_PUBLIC_KEY_1", pem()))
    got = _r18(env_dir, sec_dir)
    assert any(why in p for p in got), got


@pytest.mark.parametrize("edit", ["indent4", "indent1", "comment", "blank-inside", "trailing-space", "empty"])
def test_a_block_scalar_that_yaml_would_read_differently_is_refused(tmp_path, edit):
    env_dir, sec_dir = _copy_tree(tmp_path)
    pem = _pem()
    block = _block("SANDBOX_PROVISION_PUBLIC_KEY_1", pem)
    lines = block.split("\n")
    if edit == "indent4":
        block = _block("SANDBOX_PROVISION_PUBLIC_KEY_1", pem, indent="    ")
    elif edit == "indent1":
        block = _block("SANDBOX_PROVISION_PUBLIC_KEY_1", pem, indent=" ")
    elif edit == "comment":
        block = "\n".join(lines[:2] + ["  # note"] + lines[2:])
    elif edit == "blank-inside":
        block = "\n".join(lines[:2] + [""] + lines[2:])
    elif edit == "trailing-space":
        block = "\n".join(lines[:2] + [lines[2] + " "] + lines[3:])
    elif edit == "empty":
        block = "SANDBOX_PROVISION_PUBLIC_KEY_1: |\n"
    _replace_line(env_dir / "provision.yaml", "SANDBOX_PROVISION_PUBLIC_KEY_1", block)
    assert _r18(env_dir, sec_dir), edit


@pytest.mark.parametrize("where", ["web.yaml", "gateway.yaml"])
def test_a_block_scalar_is_refused_outside_provision(tmp_path, where):
    env_dir, sec_dir = _copy_tree(tmp_path)
    with (env_dir / where).open("a") as f:
        f.write(_block("SANDBOX_PROVISION_PUBLIC_KEY_1", _pem()))
    got = check_profile.check_all(env_dir, sec_dir)
    assert any(p.startswith(f"R10 {where}") for p in got), got


def test_a_block_scalar_under_another_name_is_refused(tmp_path):
    env_dir, sec_dir = _copy_tree(tmp_path)
    with (env_dir / "provision.yaml").open("a") as f:
        f.write(_block("SOME_OTHER_PEM", _pem()))
    assert any(p.startswith("R10 provision.yaml") for p in check_profile.check_all(env_dir, sec_dir))


@pytest.mark.parametrize("key,line,needle", [
    ("SANDBOX_PROVISION_ENABLED", 'SANDBOX_PROVISION_ENABLED: "true"', "must be the token @@SANDBOX_PROVISION_ENABLED@@"),
    ("SANDBOX_REFUSED_LB_IP_DIGESTS", 'SANDBOX_REFUSED_LB_IP_DIGESTS: "abc"', "64-hex scrypt digests"),
    ("SANDBOX_REFUSED_LB_IP_DIGESTS", f'SANDBOX_REFUSED_LB_IP_DIGESTS: "{"a" * 64},"', "64-hex scrypt digests"),
    ("SANDBOX_PROVISION_PUBLIC_KEY_2", 'SANDBOX_PROVISION_PUBLIC_KEY_2: "@@UNFILLED_PROVISION_PUBLIC_KEY_1@@"',
     "may only be the whole value of provision.yaml's SANDBOX_PROVISION_PUBLIC_KEY_1"),
    ("SANDBOX_PROVISION_PUBLIC_KEY_1", 'SANDBOX_PROVISION_PUBLIC_KEY_1: "x@@UNFILLED_PROVISION_PUBLIC_KEY_1@@"',
     "may only be the whole value"),
    ("AGENT_IDENTITY_RESERVED_ISSUERS", 'AGENT_IDENTITY_RESERVED_ISSUERS: ""', "must name at least one issuer"),
    ("AGENT_IDENTITY_RESERVED_ISSUERS", 'AGENT_IDENTITY_RESERVED_ISSUERS: " , "', "must name at least one issuer"),
    ("ISSUING_AGENT_EXCLUDED_AGENT_IDS", 'ISSUING_AGENT_EXCLUDED_AGENT_IDS: ""', "must equal web.yaml's"),
    ("ISSUING_ASSERTION_VOUCHER_AGENT_IDS", 'ISSUING_ASSERTION_VOUCHER_AGENT_IDS: "agent_0000000000000000"', "must equal web.yaml's"),
    ("DB_POOL_MAX_SIZE", 'DB_POOL_MAX_SIZE: "10"', "DB_POOL_MAX_SIZE must be '2'"),
    ("FF_ENABLE_INTERNAL_REFUND", 'FF_ENABLE_INTERNAL_REFUND: "true"', "FF_ENABLE_INTERNAL_REFUND must be off"),
    ("REAP_AGENTIC_SIMULATE_CHECKOUT", 'REAP_AGENTIC_SIMULATE_CHECKOUT: ""', "REAP_AGENTIC_SIMULATE_CHECKOUT must be"),
])
def test_each_provision_rule_refuses_a_breaking_value(tmp_path, key, line, needle):
    env_dir, sec_dir = _copy_tree(tmp_path)
    _replace_line(env_dir / "provision.yaml", key, line)
    got = check_profile.check_all(env_dir, sec_dir)
    assert any(needle in p for p in got), got


@pytest.mark.parametrize("key", ["SANDBOX_PROVISION_PUBLIC_KEY_1", "SANDBOX_PROVISION_PUBLIC_KEY_2",
                                 "SANDBOX_REFUSED_LB_IP_DIGESTS", "AGENT_IDENTITY_RESERVED_ISSUERS"])
def test_a_provision_setting_left_out_is_refused(tmp_path, key):
    env_dir, sec_dir = _copy_tree(tmp_path)
    p = env_dir / "provision.yaml"
    p.write_text("\n".join(l for l in p.read_text().splitlines() if not l.startswith(f"{key}:")) + "\n")
    assert check_profile.check_all(env_dir, sec_dir)


def test_an_a2a_pilot_list_is_still_refused_in_provision(tmp_path):
    env_dir, sec_dir = _copy_tree(tmp_path)
    with (env_dir / "provision.yaml").open("a") as f:
        f.write('A2A_RAIL_PILOT_AGENT_IDS: "agent_0000000000000000"\n')
    assert any(p.startswith("R2 provision.yaml") for p in check_profile.check_all(env_dir, sec_dir))


@pytest.mark.parametrize("svc", ["web", "worker", "gateway", "agenpaz"])
def test_provision_settings_belong_to_the_provision_profile_only(tmp_path, svc):
    env_dir, sec_dir = _copy_tree(tmp_path)
    with (env_dir / f"{svc}.yaml").open("a") as f:
        f.write('SANDBOX_PROVISION_ENABLED: "false"\n')
    got = check_profile.check_all(env_dir, sec_dir)
    assert any(p.startswith(f"R18 {svc}.yaml") for p in got), got


def test_a_reserved_issuer_web_sets_must_be_reserved_by_provision_too(tmp_path):
    env_dir, sec_dir = _copy_tree(tmp_path)
    for svc in ("web", "worker"):
        with (env_dir / f"{svc}.yaml").open("a") as f:
            f.write(f'AGENT_IDENTITY_RESERVED_ISSUERS: "https://{GW_HOST}/oauth"\n')
    got = check_profile.check_all(env_dir, sec_dir)
    assert any("must hold every issuer web.yaml reserves" in p for p in got), got


# ------------------------------------------------------------------- secrets/provision.list

def test_the_provision_list_is_exactly_its_two_mounts_and_config_names_the_same_secrets():
    lines = sorted(l for l in (SANDBOX / "secrets" / "provision.list").read_text().splitlines() if l.strip())
    assert lines == ["DATABASE_URL=SANDBOX_PROVISION_DATABASE_URL",
                     "SANDBOX_PROVISION_OWNER_SECRET=SANDBOX_PROVISION_OWNER_SECRET"]
    res = subprocess.run(["bash", "-c", f". {SANDBOX / 'config.sh'} && echo $PROVISION_SECRETS"],
                         capture_output=True, text=True)
    assert sorted(res.stdout.split()) == sorted(l.split("=", 1)[1] for l in lines), res.stderr


@pytest.mark.parametrize("line", ["DATABASE_URL=DATABASE_URL", "REAP_API_KEY=REAP_API_KEY",
                                  "SANDBOX_PROVISION_DATABASE_URL=SANDBOX_PROVISION_DATABASE_URL"])
def test_the_provision_list_may_hold_nothing_else(tmp_path, line):
    env_dir, sec_dir = _copy_tree(tmp_path)
    p = sec_dir / "provision.list"
    if line.startswith("DATABASE_URL="):
        p.write_text(p.read_text().replace("DATABASE_URL=SANDBOX_PROVISION_DATABASE_URL", line))
    else:
        p.write_text(p.read_text() + line + "\n")
    got = check_profile.check_all(env_dir, sec_dir)
    assert any(x.startswith("R18 provision.list: must be exactly") for x in got), got


@pytest.mark.parametrize("lst", ["web", "worker", "gateway", "agenpaz", "ops"])
@pytest.mark.parametrize("secret", ["SANDBOX_PROVISION_DATABASE_URL", "SANDBOX_PROVISION_OWNER_SECRET"])
def test_no_other_list_mounts_the_provision_secrets(tmp_path, lst, secret):
    env_dir, sec_dir = _copy_tree(tmp_path)
    with (sec_dir / f"{lst}.list").open("a") as f:
        f.write(f"PROVISION_X_SECRET={secret}\n")
    got = check_profile.check_all(env_dir, sec_dir)
    assert any("may only be mounted by ['provision']" in x for x in got), got


# ------------------------------------------------------------------- deploy: shape, command, probe
from tests.test_sandbox_infra import _deploy, _fake_gcloud, _named, _sandbox_copy  # noqa: E402


def _service_deploy(calls, svc):
    got = [c for c in _named(calls, "run", "deploy", svc) if "jobs" not in c]
    assert len(got) == 1, calls
    return got[0]


def _flag(argv, name):
    return argv[argv.index(name) + 1]


def test_provision_deploys_with_its_own_shape_command_account_and_secrets(tmp_path):
    res, calls = _deploy(tmp_path, "existing", services="provision")
    assert res.returncode == 0, res.stdout + res.stderr
    argv = _service_deploy(calls, "provision")
    assert _flag(argv, "--service-account") == f"sa-sandbox-provision@{PROJECT}.iam.gserviceaccount.com"
    assert _flag(argv, "--ingress") == "internal-and-cloud-load-balancing"
    assert "--allow-unauthenticated" in argv
    assert (_flag(argv, "--min-instances"), _flag(argv, "--max-instances"), _flag(argv, "--concurrency"),
            _flag(argv, "--cpu"), _flag(argv, "--memory")) == ("1", "2", "40", "1", "512Mi")
    assert "--cpu-throttling" in argv and "--no-cpu-throttling" not in argv
    assert (_flag(argv, "--network"), _flag(argv, "--subnet"), _flag(argv, "--vpc-egress")) == ("sandbox-vpc", "sandbox-run", "all-traffic")
    assert "/pivota-shared/pivota/backend@sha256:" in _flag(argv, "--image")
    # uvicorn on provision_app, on Cloud Run's PORT, through sh so ${PORT} expands in the container
    assert "--command=sh" in argv
    args = next(a for a in argv if a.startswith("--args="))
    assert args == '--args=^|^-c|exec uvicorn provision_app:app --host 0.0.0.0 --port "${PORT:-8080}"'
    assert sorted(_flag(argv, "--set-secrets").split(",")) == [
        "DATABASE_URL=SANDBOX_PROVISION_DATABASE_URL:latest",
        "SANDBOX_PROVISION_OWNER_SECRET=SANDBOX_PROVISION_OWNER_SECRET:latest"]
    # its health probe asks the provision healthz on the candidate and wants {"ok": true}
    probe = next(c for c in _named(calls, "jobs", "deploy") if "sandbox-probe" in c)
    pargs = next(a for a in probe if a.startswith("--args=")).split("|")
    assert pargs[-3].endswith(f"---provision-{PN}.us-west1.run.app/_provision/v1/healthz")
    assert pargs[-2] == f"https://provision-{PN}.us-west1.run.app" and pargs[-1] == "json-ok"
    envs = [json.loads(l) for l in (tmp_path / "envfiles.jsonl").read_text().splitlines()]
    (svc, text), = envs
    assert svc == "provision" and 'SANDBOX_PROVISION_ENABLED: "true"' in text      # config.sh, since step 5
    assert 'PIVOTA_SERVICE_NAME: "provision"' in text


def test_the_default_release_never_deploys_provision_and_web_keeps_the_images_command(tmp_path):
    res, calls = _deploy(tmp_path, "existing", services="web worker gateway agenpaz", drop_env=("SERVICES",))
    assert res.returncode == 0, res.stdout + res.stderr
    deployed = {c[c.index("deploy") + 1] for c in _named(calls, "run", "deploy") if "jobs" not in c}
    assert deployed == {"web", "worker", "gateway", "agenpaz"}
    for svc in deployed:
        argv = _service_deploy(calls, svc)
        assert not [a for a in argv if a.startswith(("--command", "--args"))], svc
        assert "sa-sandbox-provision" not in " ".join(argv)
    probes = [c for c in _named(calls, "jobs", "deploy") if "sandbox-probe" in c]
    assert all(next(a for a in c if a.startswith("--args=")).split("|")[-1] == "status-only" for c in probes)
    assert all(next(a for a in c if a.startswith("--args=")).split("|")[-3].endswith("/health") for c in probes)


def _probe_program(calls):
    probe = next(c for c in _named(calls, "jobs", "deploy") if "sandbox-probe" in c)
    arg = next(a for a in probe if a.startswith("--args="))
    assert arg.startswith("--args=^|^")             # gcloud's alternate delimiter: the program holds commas
    parts = arg[len("--args=^|^"):].split("|")
    assert parts[0] == "-c" and len(parts) == 5     # -c, the program, url, audience, body mode
    return parts[1]


class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]


@pytest.mark.parametrize("body,mode,ok", [
    (b'{"ok": true, "enabled": false}', "json-ok", True),
    (b'{"ok": false}', "json-ok", False),
    (b'{"ok": "true"}', "json-ok", False),
    (b'not json', "json-ok", False),
    (b'[]', "json-ok", False),
    (b'not json', "status-only", True),
])
def test_the_probe_program_wants_ok_true_for_provision(tmp_path, monkeypatch, body, mode, ok):
    res, calls = _deploy(tmp_path, "existing", services="provision")
    assert res.returncode == 0, res.stderr
    program = _probe_program(calls)
    import urllib.request
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(req.full_url)
        return _Resp(200, b"id-token") if "metadata.google.internal" in req.full_url else _Resp(200, body)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(sys, "argv", ["-c", "https://x/_provision/v1/healthz", "https://aud", mode])
    with pytest.raises(SystemExit) as e:
        exec(compile(program, "<probe>", "exec"), {"__name__": "__main__"})
    assert (e.value.code == 0) is ok
    assert seen[-1] == "https://x/_provision/v1/healthz"


def test_a_provision_secret_without_a_version_stops_only_a_provision_deploy(tmp_path):
    wrap = tmp_path / "gcloud-wrap"
    wrap.write_text(f"""#!/bin/sh
case "$*" in *"secrets versions list SANDBOX_PROVISION_"*) exit 0 ;; esac
exec {tmp_path / 'gcloud'} "$@"
""")
    wrap.chmod(0o755)
    res, calls = _deploy(tmp_path, "existing", services="provision", extra_env={"GCLOUD": str(wrap)})
    assert res.returncode != 0 and "secrets missing" in res.stdout + res.stderr
    assert not _named(calls, "run", "deploy")
    shutil.rmtree(tmp_path / "be"); shutil.rmtree(tmp_path / "gw")
    shutil.rmtree(tmp_path / "be-origin"); shutil.rmtree(tmp_path / "gw-origin")
    (tmp_path / "calls.jsonl").unlink()
    res, calls = _deploy(tmp_path, "existing", services="web", extra_env={"GCLOUD": str(wrap)})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "secret SANDBOX_PROVISION_OWNER_SECRET has no enabled version (no service in this run mounts it" in res.stdout


@pytest.mark.parametrize("svc,old,new", [
    ("provision", "provision) echo \"$BACKEND_PIN $SA_PROVISION", "provision) echo \"$BACKEND_PIN $SA_BACKEND"),
    ("web", 'web)     echo "$BACKEND_PIN $SA_BACKEND', 'web)     echo "$BACKEND_PIN $SA_PROVISION'),
])
def test_only_provision_runs_as_the_provision_account(tmp_path, svc, old, new):
    tree = _sandbox_copy(tmp_path / "tree")
    p = tree / "deploy_sandbox.sh"
    assert old in p.read_text()
    p.write_text(p.read_text().replace(old, new, 1))
    res, calls = _deploy(tmp_path, "existing", release_tree=tree, services=svc)
    assert res.returncode == 2 and "provision runs as" in res.stderr, res.stdout + res.stderr
    assert not _named(calls, "run", "deploy")


# ------------------------------------------------------------------- bootstrap: account, secrets, grants

def _dry(tmp_path, phase, fake=None):
    fake = fake or _fake_gcloud(tmp_path)
    env = {**os.environ, "GCLOUD": str(fake), "HOME": str(tmp_path), "BILLING_ACCOUNT": "000000-000000-000000"}
    env.pop("APPLY", None)
    res = subprocess.run(["bash", str(SANDBOX / "bootstrap_sandbox.sh"), phase], env=env, capture_output=True,
                         text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    plan = [l.split("[dry-run] ", 1)[1] for l in (res.stdout + res.stderr).splitlines() if "[dry-run] " in l]
    return res, plan


def _grants(plan, member_word):
    out = []
    for l in plan:
        if "add-iam-policy-binding" in l and member_word in l:
            role = re.search(r"--role=(\S+)", l).group(1)
            target = l.split("add-iam-policy-binding ", 1)[1].split()[0]
            kind = "project" if " projects add-iam-policy-binding" in l else (
                "registry" if "artifacts repositories" in l else "secret")
            out.append((kind, target, role))
    return sorted(out)


def test_the_provision_account_gets_exactly_accessor_on_its_two_secrets(tmp_path):
    _, plan = _dry(tmp_path, "iam")
    assert any("iam service-accounts create sa-sandbox-provision" in l for l in plan)
    assert _grants(plan, "sa-sandbox-provision@") == [
        ("secret", "SANDBOX_PROVISION_DATABASE_URL", "roles/secretmanager.secretAccessor"),
        ("secret", "SANDBOX_PROVISION_OWNER_SECRET", "roles/secretmanager.secretAccessor")]


def test_the_ops_account_may_add_versions_to_the_two_provision_secrets_and_gains_nothing_else(tmp_path):
    _, plan = _dry(tmp_path, "iam")
    ops = _grants(plan, "sa-sandbox-ops@")
    adder = [g for g in ops if g[2] == "roles/secretmanager.secretVersionAdder"]
    assert adder == [("secret", "SANDBOX_PROVISION_DATABASE_URL", "roles/secretmanager.secretVersionAdder"),
                     ("secret", "SANDBOX_PROVISION_OWNER_SECRET", "roles/secretmanager.secretVersionAdder")]
    rest = [g for g in ops if g not in adder]
    ops_list = sorted(l.split("=", 1)[1] for l in (SANDBOX / "secrets" / "ops.list").read_text().split())
    assert sorted(g[1] for g in rest if g[0] == "secret") == ops_list
    assert all(g[2] == "roles/secretmanager.secretAccessor" for g in rest if g[0] == "secret")
    assert not [g for g in ops if g[0] == "secret" and g[1].startswith("SANDBOX_PROVISION_")
                and g[2] != "roles/secretmanager.secretVersionAdder"], "the ops job never READS a provision secret"


def test_the_bootstrap_creates_the_two_provision_secrets_empty_and_labelled(tmp_path):
    res, plan = _dry(tmp_path, "secrets")
    created = [l for l in plan if " secrets create SANDBOX_PROVISION_" in l]
    assert len(created) == 2, plan
    assert any("SANDBOX_PROVISION_DATABASE_URL" in l and "--labels=env=sandbox\\,origin=sandbox-cloudsql" in l for l in created), created
    assert any("SANDBOX_PROVISION_OWNER_SECRET" in l and "--labels=env=sandbox\\,origin=minted-in-sandbox" in l for l in created), created
    out = res.stdout + res.stderr
    assert "generate a value and add it as the first version of SANDBOX_PROVISION" not in out
    assert not [l for l in plan if "versions add" in l and "SANDBOX_PROVISION" in l]


def test_a_rerun_creates_nothing_that_exists(tmp_path):
    fake = tmp_path / "gcloud-ok"
    fake.write_text(f"#!{sys.executable}\nimport sys\nprint('x')\nsys.exit(0)\n")   # every describe/list succeeds
    fake.chmod(0o755)
    _, plan = _dry(tmp_path, "iam", fake=fake)
    assert not [l for l in plan if "service-accounts create" in l]
    _, plan = _dry(tmp_path, "secrets", fake=fake)
    assert not [l for l in plan if " secrets create " in l]


# ------------------------------------------------------------------- sql/provision_role.sql, read as text
ROLE_SQL = SANDBOX / "sql" / "provision_role.sql"
#: The design's grant set (4.1 "Service, role and reachability"), object by object.
WANT_GRANTS = {
    ("TABLE", "public.agents"): {"SELECT", "INSERT", "UPDATE"},
    ("TABLE", "public.api_keys"): {"SELECT", "INSERT", "UPDATE"},
    ("TABLE", "public.agent_identity_issuers"): {"SELECT", "INSERT", "UPDATE"},
    ("SEQUENCE", "public.agents_id_seq"): {"USAGE"},
    ("SEQUENCE", "public.api_keys_id_seq"): {"USAGE"},
    ("SEQUENCE", "public.agent_identity_issuers_id_seq"): {"USAGE"},
    ("TABLE", "public.sandbox_agent_owners"): {"SELECT", "INSERT"},
    ("TABLE", "public.provision_requests"): {"SELECT", "INSERT", "DELETE"},
    ("TABLE", "public.provision_idempotency"): {"SELECT", "INSERT", "DELETE"},
    ("TABLE", "public.reap_agentic_purchases"): {"SELECT"},
    ("SCHEMA", "public"): {"USAGE"},
}
#: and CONNECT on the database it runs in (by current_database(): see the test below)


def _sql_statements(text: str) -> list[str]:
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("--"))
    return [" ".join(s.split()) for s in code.split(";") if s.strip()]


def test_the_role_file_grants_exactly_the_designed_set():
    got: dict = {}
    for st in _sql_statements(ROLE_SQL.read_text()):
        m = re.fullmatch(r"GRANT ([A-Z, ]+) ON (TABLE|SEQUENCE|DATABASE|SCHEMA) (.+) TO sandbox_provision", st)
        if st.startswith("GRANT"):
            assert m, st
            privs = {p.strip() for p in m.group(1).split(",")}
            for obj in (o.strip() for o in m.group(3).split(",")):
                key = (m.group(2), obj)
                assert key not in got, f"{key} granted twice"
                got[key] = privs
    assert got == WANT_GRANTS
    # no GRANT anywhere else (inside a DO block, say) than the statements parsed above and the database one below
    code_only = "\n".join(l for l in ROLE_SQL.read_text().splitlines() if not l.lstrip().startswith("--"))
    parsed = [st for st in _sql_statements(ROLE_SQL.read_text()) if st.startswith("GRANT")]
    assert len(re.findall(r"\bGRANT\b", code_only)) == len(parsed) + 1
    # CONNECT is granted on the database the run is in (checked to be the sandbox's), never on a typed name
    code = ROLE_SQL.read_text()
    assert not re.search(r"(GRANT|REVOKE)[^;']* ON DATABASE (?!%I)", code)
    assert re.findall(r"EXECUTE format\('((?:GRANT|REVOKE)[^']*DATABASE[^']*)', current_database\(\)\)", code) == [
        "REVOKE ALL ON DATABASE %I FROM sandbox_provision", "GRANT CONNECT ON DATABASE %I TO sandbox_provision"]
    # the closing check's own list is the same set (it is what refuses anything more)
    post = re.search(r"v_want CONSTANT text\[\] := ARRAY\[(.*?)\];", ROLE_SQL.read_text(), re.S).group(1)
    listed = {tuple(x.split(":")) for x in re.findall(r"'([^']+)'", post)}
    want_rel = {(obj, p) for (kind, obj), ps in WANT_GRANTS.items() if kind in ("TABLE", "SEQUENCE") for p in ps}
    assert listed == want_rel


def test_the_role_file_holds_no_password_and_nothing_but_the_role():
    text = ROLE_SQL.read_text()
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("--"))
    assert re.findall(r"PASSWORD\s+\S+", code) == ["PASSWORD :'role_verifier';"]
    assert "\\getenv role_verifier SBX_PROVISION_ROLE_VERIFIER" in code
    for bad in ("DEFAULT PRIVILEGES", "GRANT ALL", "WITH GRANT OPTION", "SUPERUSER ", "CREATEDB ", "CREATEROLE "):
        assert not [l for l in code.splitlines() if bad in l and "NO" + bad.strip() not in l], bad
    assert "SET LOCAL search_path = pg_catalog, pg_temp;" in code
    # CREATE only for the role; every object named is schema-qualified
    assert re.findall(r"\bCREATE ([A-Z]+)\b", code) == ["ROLE"]
    for st in _sql_statements(code):
        if st.startswith(("GRANT", "REVOKE")) and (" ON TABLE " in st or " ON SEQUENCE " in st):
            objs = st.split(" ON ", 1)[1].split(" ", 1)[1].rsplit(" TO ", 1)[0].rsplit(" FROM ", 1)[0]
            assert all(o.strip().startswith("public.") for o in objs.split(",")), st
    # the database name the file insists on is the sandbox's (config.sh DB_NAME)
    res = subprocess.run(["bash", "-c", f". {SANDBOX / 'config.sh'} && echo $DB_NAME"], capture_output=True, text=True)
    assert res.stdout.strip() == "pivota" and "current_database() <> 'pivota'" in code


def test_the_role_file_reaches_a_job_through_the_alternate_argument_delimiter():
    # like sql/schema_apply_role.sh: a kit may pass it through gcloud's ^@^ delimiter
    assert "@@" not in ROLE_SQL.read_text()


# ------------------------------------------------------------------- config.local.sh: the allowlist
def _config_with(tmp_path, ranges):
    cfg = tmp_path / "config.local.sh"
    cfg.write_text(_local_config_text(ranges))
    return subprocess.run(["bash", "-c", f'. "{SANDBOX / "config.sh"}" && printf "%s" "$PROVISION_ALLOWED_SOURCE_RANGES"'],
                          env={**os.environ, "SANDBOX_LOCAL_CONFIG": str(cfg)}, capture_output=True, text=True)


def _ip(*o):
    return ".".join(str(x) for x in o)


@pytest.mark.parametrize("ranges", [
    ALLOWED_RANGE, f"{_ip(11, 7, 7, 0)}/24", f"{ALLOWED_RANGE},{_ip(12, 1, 2, 3)}/32", ""])
def test_good_allowlists_load(tmp_path, ranges):
    res = _config_with(tmp_path, ranges)
    assert res.returncode == 0 and res.stdout == ranges, res.stderr


@pytest.mark.parametrize("ranges,why", [
    (f"{_ip(203, 0, 113, 7)}/32", "reserved"),               # RFC 5737: never a real source
    (f"{_ip(10, 1, 2, 3)}/32", "reserved"),                  # private
    (f"{_ip(100, 64, 0, 1)}/32", "reserved"),                # CGNAT
    (f"{_ip(127, 0, 0, 1)}/32", "reserved"),
    (f"{_ip(0, 0, 0, 0)}/0", "/24"),                          # everyone
    (f"{_ip(11, 0, 0, 0)}/8", "/24"),                         # too wide
    (f"{_ip(11, 7, 7, 7)}/24", "boundary"),                   # host bits set
    (f"{ALLOWED_IP}", "a.b.c.d/nn"),                          # no prefix
    (f"{ALLOWED_RANGE}, {_ip(12, 1, 2, 3)}/32", "a.b.c.d/nn"),  # a space
    (f"{ALLOWED_RANGE},{ALLOWED_RANGE}", "overlap"),
    (",".join(f"{_ip(12, 1, 2, i)}/32" for i in range(6)), "more than 5"),
    (f"{ALLOWED_RANGE};touch x", "a.b.c.d/nn"),
])
def test_bad_allowlists_refuse(tmp_path, ranges, why):
    res = _config_with(tmp_path, ranges)
    assert res.returncode == 2 and "PROVISION_ALLOWED_SOURCE_RANGES" in res.stderr, res.stdout + res.stderr
    assert why in res.stderr, res.stderr
    assert not (tmp_path / "x").exists()


def test_the_allowlist_may_be_set_only_once(tmp_path):
    cfg = tmp_path / "config.local.sh"
    cfg.write_text(_local_config_text() + f"PROVISION_ALLOWED_SOURCE_RANGES={ALLOWED_RANGE}\n")
    res = subprocess.run(["bash", "-c", f'. "{SANDBOX / "config.sh"}"'],
                         env={**os.environ, "SANDBOX_LOCAL_CONFIG": str(cfg)}, capture_output=True, text=True)
    assert res.returncode == 2 and "set twice" in res.stderr


# ------------------------------------------------------------------- setup_sandbox_lb.sh: armor + path
def _armor_fake(tmp_path, *, exists: bool, rules=(1000, 2147483647), allow_rule_exists=True, policy=None):
    log = tmp_path / "calls.jsonl"
    fake = tmp_path / "gcloud"
    if policy is None:
        policy = json.dumps({"name": "sandbox-provision-allow", "rules": [{"priority": p} for p in rules]})
    made = tmp_path / "policy-made"                        # a create makes the policy (default rule only)
    fake.write_text(f"""#!{sys.executable}
import json, os, sys
a = sys.argv[1:]
open({str(log)!r}, "a").write(json.dumps(a) + "\\n")
exists = {exists!r} or os.path.exists({str(made)!r})
if "security-policies" in a and "rules" in a and "describe" in a:
    sys.exit(0 if {allow_rule_exists!r} and {exists!r} else 1)
if "security-policies" in a and "create" in a and "rules" not in a:
    open({str(made)!r}, "w").close(); sys.exit(0)
if "security-policies" in a and "describe" in a:
    if not exists: sys.exit(1)
    if "--format=json" in a:
        print({policy!r} if {exists!r} else json.dumps({{"rules": [{{"priority": 2147483647}}]}}))
    sys.exit(0)
if "url-maps" in a and "import" in a:
    src = [x for x in a if x.startswith("--source=")][0].split("=", 1)[1]
    open({str(tmp_path / "urlmap.yaml")!r}, "w").write(open(src).read())
sys.exit(0)                         # everything else exists / succeeds
""")
    fake.chmod(0o755)
    return fake


def _lb(tmp_path, fake, apply=True, cfg_text=None):
    env = {**os.environ, "GCLOUD": str(fake)}
    env.pop("APPLY", None)
    if apply:
        env["APPLY"] = "1"
    if cfg_text is not None:
        cfg = tmp_path / "config.local.sh"
        cfg.write_text(cfg_text)
        env["SANDBOX_LOCAL_CONFIG"] = str(cfg)
    res = subprocess.run(["bash", str(SANDBOX / "setup_sandbox_lb.sh")], env=env, capture_output=True, text=True,
                         timeout=60)
    log = tmp_path / "calls.jsonl"
    calls = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    return res, calls


def _idx(calls, pred):
    hits = [i for i, c in enumerate(calls) if pred(c)]
    assert hits, calls
    return hits


@pytest.mark.parametrize("exists", [False, True])
def test_the_provision_path_is_routed_only_after_the_allowlist_is_attached(tmp_path, exists):
    res, calls = _lb(tmp_path, _armor_fake(tmp_path, exists=exists, allow_rule_exists=exists))
    assert res.returncode == 0, res.stdout + res.stderr
    created = [c for c in calls if c[2:5] == ["compute", "security-policies", "create"]]
    assert len(created) == (0 if exists else 1)
    default = _idx(calls, lambda c: c[2:6] == ["compute", "security-policies", "rules", "update"] and c[6] == "2147483647")
    assert calls[default[0]][7:] == ["--security-policy=sandbox-provision-allow", "--action=deny-403",
                                     "--description=default: deny"]
    verb = "update" if exists else "create"
    allow = _idx(calls, lambda c: c[2:6] == ["compute", "security-policies", "rules", verb] and c[6] == "1000")
    assert f"--expression=inIpRange(origin.ip, '{ALLOWED_RANGE}')" in calls[allow[0]]
    assert "--action=allow" in calls[allow[0]]
    attach = _idx(calls, lambda c: c[2:5] == ["compute", "backend-services", "update"])
    assert len(attach) == 1 and calls[attach[0]][5:] == ["sandbox-bes-provision", "--global",
                                                         "--security-policy=sandbox-provision-allow"]
    imp = _idx(calls, lambda c: c[2:5] == ["compute", "url-maps", "import"] and "sandbox-urlmap" in c)
    assert default[0] < allow[0] < attach[0] < imp[0]
    assert not [c for c in calls if "delete" in c]
    m = yaml.safe_load((tmp_path / "urlmap.yaml").read_text())
    pms = {pm["name"]: pm for pm in m["pathMatchers"]}
    assert pms["pm-gateway"]["pathRules"] == [{"paths": ["/_provision/*"],
                                               "service": pms["pm-gateway"]["defaultService"].replace("bes-gateway", "bes-provision")}]
    assert pms["pm-gateway"]["defaultService"].endswith("/sandbox-bes-gateway")
    assert "pathRules" not in pms["pm-agenpaz"] and pms["pm-agenpaz"]["defaultService"].endswith("/sandbox-bes-agenpaz")


def test_several_ranges_make_one_or_expression(tmp_path):
    two = f"{ALLOWED_RANGE},{_ip(12, 1, 2, 0)}/24"
    res, calls = _lb(tmp_path, _armor_fake(tmp_path, exists=True), cfg_text=_local_config_text(two))
    assert res.returncode == 0, res.stderr
    allow = [c for c in calls if c[2:6] == ["compute", "security-policies", "rules", "update"] and c[6] == "1000"]
    assert f"--expression=inIpRange(origin.ip, '{ALLOWED_RANGE}') || inIpRange(origin.ip, '{_ip(12, 1, 2, 0)}/24')" in allow[0]


@pytest.mark.parametrize("ranges", [None, ""])
def test_no_allowlist_refuses_before_anything_is_made(tmp_path, ranges):
    res, calls = _lb(tmp_path, _armor_fake(tmp_path, exists=False), cfg_text=_local_config_text(ranges))
    assert res.returncode == 2 and "PROVISION_ALLOWED_SOURCE_RANGES is empty" in res.stderr, res.stdout + res.stderr
    assert calls == []


def test_dns_mode_needs_no_allowlist(tmp_path):
    env = {**os.environ, "GCLOUD": str(_armor_fake(tmp_path, exists=False))}
    cfg = tmp_path / "config.local.sh"
    cfg.write_text(_local_config_text(None))
    env["SANDBOX_LOCAL_CONFIG"] = str(cfg)
    res = subprocess.run(["bash", str(SANDBOX / "setup_sandbox_lb.sh"), "dns"], env=env, capture_output=True,
                         text=True, timeout=60)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize("rules", [(1000, 900, 2147483647), (1000, 2147483647, 5), (2147483647, 1001)])
def test_a_rule_this_script_did_not_make_stops_the_run_and_is_never_deleted(tmp_path, rules):
    res, calls = _lb(tmp_path, _armor_fake(tmp_path, exists=True, rules=rules))
    assert res.returncode == 1 and "that this script did not make" in res.stderr, res.stdout + res.stderr
    assert "rules delete" in res.stderr                      # named for a human, never run
    assert not [c for c in calls if "delete" in c]
    assert not [c for c in calls if c[2:6] == ["compute", "security-policies", "rules", "update"]]
    assert not [c for c in calls if "url-maps" in c and "import" in c]
    assert not [c for c in calls if c[2:5] == ["compute", "backend-services", "update"]]


@pytest.mark.parametrize("policy", ["{", "", '{"rules": [{"priority": "1000; rm"}]}', '{"rules": [{}]}'])
def test_an_unreadable_policy_stops_an_apply(tmp_path, policy):
    res, calls = _lb(tmp_path, _armor_fake(tmp_path, exists=True, policy=policy))
    assert res.returncode == 1 and "could not read sandbox-provision-allow" in res.stderr, res.stderr
    assert not [c for c in calls if "url-maps" in c and "import" in c]


def test_the_lb_dry_run_plans_the_armor_and_the_path(tmp_path):
    res, calls = _lb(tmp_path, _fake_gcloud(tmp_path), apply=False)
    assert res.returncode == 0, res.stderr
    out = res.stdout + res.stderr
    for want in ("security-policies create sandbox-provision-allow", "rules update 2147483647",
                 "rules create 1000", "backend-services update sandbox-bes-provision --global --security-policy=sandbox-provision-allow",
                 "paths: ['/_provision/*']", "service: https://www.googleapis.com/compute/v1/projects/pivota-sandbox/global/backendServices/sandbox-bes-provision",
                 "network-endpoint-groups create sandbox-neg-provision", "--cloud-run-service=provision",
                 "backend-services create sandbox-bes-provision --global --load-balancing-scheme=EXTERNAL_MANAGED --enable-logging --logging-sample-rate=1.0"):
        assert want in out, want


# ------------------------------------------------------------------- verify_checks.py: provision
SAP = f"sa-sandbox-provision@{PROJECT}.iam.gserviceaccount.com"
OPS_M = f"serviceAccount:sa-sandbox-ops@{PROJECT}.iam.gserviceaccount.com"
PROV_SECRETS = ["SANDBOX_PROVISION_DATABASE_URL", "SANDBOX_PROVISION_OWNER_SECRET"]
API = f"https://www.googleapis.com/compute/v1/projects/{PROJECT}"


def _pol(*pairs):
    return {"bindings": [{"role": r, "members": [m]} for r, m in pairs]}


def _prov_spec(**over):
    c = {"image": "us-west1-docker.pkg.dev/pivota-shared/pivota/backend@sha256:" + "a" * 64,
         "command": ["sh"], "args": ["-c", 'exec uvicorn provision_app:app --host 0.0.0.0 --port "${PORT:-8080}"'],
         "env": [{"name": "PIVOTA_ENV", "value": "sandbox"}, {"name": "GOOGLE_CLOUD_PROJECT", "value": PROJECT},
                 {"name": "DATABASE_URL", "valueFrom": {"secretKeyRef": {"name": PROV_SECRETS[0], "key": "latest"}}},
                 {"name": "SANDBOX_PROVISION_OWNER_SECRET",
                  "valueFrom": {"secretKeyRef": {"name": PROV_SECRETS[1], "key": "latest"}}}]}
    c.update(over.pop("container", {}))
    spec = {"metadata": {"annotations": {"run.googleapis.com/ingress": over.pop("ingress", "internal-and-cloud-load-balancing")}},
            "spec": {"template": {"metadata": {"annotations": {"autoscaling.knative.dev/minScale": over.pop("min", "1")}},
                                  "spec": {"serviceAccountName": over.pop("sa", SAP), "containers": [c]}}}}
    assert not over
    return spec


def _prov_run(spec):
    return vc.run_service(spec, PROJECT, PN, "provision", SAP, PROV_SECRETS)


def test_verify_run_service_provision_holds_and_each_break_fails():
    assert _prov_run(_prov_spec()) == []
    assert _prov_run(_prov_spec(min="2")) == []
    for bad in [dict(ingress="all"), dict(ingress="internal"), dict(min="0"), dict(min=""),
                dict(sa=f"sa-backend@{PROJECT}.iam.gserviceaccount.com"),
                dict(container={"command": None, "args": None}),
                dict(container={"args": ["-c", "exec uvicorn main:app --host 0.0.0.0 --port 8080"]})]:
        assert _prov_run(_prov_spec(**bad)), bad
    one = _prov_spec()
    one["spec"]["template"]["spec"]["containers"][0]["env"].pop()             # only one of its two secrets
    assert any("is not mounted" in p for p in _prov_run(one))
    extra = _prov_spec()
    extra["spec"]["template"]["spec"]["containers"][0]["env"].append(
        {"name": "REAP_API_KEY", "valueFrom": {"secretKeyRef": {"name": "REAP_API_KEY", "key": "latest"}}})
    assert any("does not name" in p for p in _prov_run(extra))
    a2a = _prov_spec()
    a2a["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "A2A_RAIL_PILOT_AGENT_IDS", "value": "x"})
    assert _prov_run(a2a)
    # the provision-only checks do not apply to other services (web has no ingress annotation in these fixtures)
    assert not [p for p in vc.run_service(_prov_spec(ingress="all"), PROJECT, PN, "gateway", SAP, PROV_SECRETS)
                if "ingress" in p]


def test_verify_the_deploy_command_is_the_one_verify_expects():
    text = (SANDBOX / "deploy_sandbox.sh").read_text()
    args = vc.PROVISION_COMMAND[1]
    assert f"'--args=^|^{args[0]}|{args[1]}'" in text and "--command=sh" in text and vc.PROVISION_COMMAND[0] == ["sh"]


def test_verify_allusers_may_invoke_provision_but_not_worker():
    assert vc.run_invoker(_pol(("roles/run.invoker", "allUsers")), PROJECT, PN, "provision") == []
    assert vc.run_invoker(_pol(("roles/run.invoker", "allUsers")), PROJECT, PN, "worker")
    item = {"resource": f"//run.googleapis.com/projects/{PROJECT}/locations/us-west1/services/provision",
            "policy": _pol(("roles/run.invoker", "allUsers"))}
    assert vc.sandbox_resources([item], PROJECT, PN) == []


def test_verify_secret_policy_wants_exactly_the_ops_adder_on_provision_secrets():
    sap, adder = f"serviceAccount:{SAP}", "roles/secretmanager.secretVersionAdder"
    ok = _pol(("roles/secretmanager.secretAccessor", sap), (adder, OPS_M))
    assert vc.secret_policy(ok, expect=[sap], expect_adder=[OPS_M]) == []
    assert vc.secret_policy(ok, expect=[sap])                                                  # adder where none expected
    assert vc.secret_policy(_pol(("roles/secretmanager.secretAccessor", sap)), expect=[sap], expect_adder=[OPS_M])
    assert vc.secret_policy({"bindings": ok["bindings"] + _pol((adder, f"serviceAccount:{SAP}"))["bindings"]},
                            expect=[sap], expect_adder=[OPS_M])
    assert vc.secret_policy({"bindings": ok["bindings"] + _pol(("roles/secretmanager.secretAccessor", OPS_M))["bindings"]},
                            expect=[sap], expect_adder=[OPS_M])


def _good_armor(ranges=(ALLOWED_RANGE,)):
    return {"name": "sandbox-provision-allow", "type": "CLOUD_ARMOR", "rules": [
        {"priority": 1000, "action": "allow", "preview": False, "match": {"expr": {"expression": vc.armor_expression(ranges)}}},
        {"priority": 2147483647, "action": "deny(403)", "match": {"versionedExpr": "SRC_IPS_V1", "config": {"srcIpRanges": ["*"]}}}]}


def test_verify_armor_is_exact():
    assert vc.provision_armor(_good_armor(), allowed_range=[ALLOWED_RANGE]) == []
    assert vc.provision_armor(_good_armor(), allowed_range=[])                                 # config empty: not verified
    assert vc.provision_armor(_good_armor(), allowed_range=[f"{_ip(12, 1, 2, 3)}/32"])         # another range
    for mutate in [lambda p: p["rules"][1].update(action="allow"), lambda p: p["rules"][0].update(action="deny(403)"),
                   lambda p: p["rules"][0].update(preview=True), lambda p: p["rules"].pop(0), lambda p: p["rules"].pop(),
                   lambda p: p["rules"].append({"priority": 900, "action": "allow", "match": {"expr": {"expression": "true"}}}),
                   lambda p: p["rules"][0]["match"]["expr"].update(expression=f"inIpRange(origin.ip, '{_ip(0, 0, 0, 0)}/0')"),
                   lambda p: p["rules"][0]["match"].update(config={"srcIpRanges": ["*"]}),
                   lambda p: p.update(name="other")]:
        pol = _good_armor()
        mutate(pol)
        assert vc.provision_armor(pol, allowed_range=[ALLOWED_RANGE]), pol


def _good_bes():
    return {"name": "sandbox-bes-provision", "securityPolicy": f"{API}/global/securityPolicies/sandbox-provision-allow",
            "backends": [{"group": f"{API}/regions/us-west1/networkEndpointGroups/sandbox-neg-provision"}],
            "logConfig": {"enable": True, "sampleRate": 1.0}}


def test_verify_backend_and_neg_are_exact():
    assert vc.provision_backend(_good_bes()) == []
    for mutate in [lambda b: b.pop("securityPolicy"), lambda b: b.update(securityPolicy=f"{API}/global/securityPolicies/x"),
                   lambda b: b["backends"].append({"group": f"{API}/regions/us-west1/networkEndpointGroups/sandbox-neg-gateway"}),
                   lambda b: b.update(backends=[]), lambda b: b.update(logConfig={"enable": True, "sampleRate": 0.5}),
                   lambda b: b.update(edgeSecurityPolicy="x")]:
        b = _good_bes()
        mutate(b)
        assert vc.provision_backend(b), b
    neg = {"networkEndpointType": "SERVERLESS", "cloudRun": {"service": "provision"}}
    assert vc.provision_neg(neg) == []
    assert vc.provision_neg({**neg, "cloudRun": {"service": "gateway"}})
    assert vc.provision_neg({**neg, "cloudRun": {"service": "provision", "tag": "x"}})


def test_verify_reads_back_what_setup_sandbox_lb_writes(tmp_path):
    """Real producer -> real consumer: the url map and the armor expression setup_sandbox_lb.sh applies pass the
    checks verify_sandbox.sh runs on them, and the map before provision exists has no provision route."""
    res, calls = _lb(tmp_path, _armor_fake(tmp_path, exists=False, allow_rule_exists=False))
    assert res.returncode == 0, res.stderr
    m = yaml.safe_load((tmp_path / "urlmap.yaml").read_text())
    assert vc.url_map(m, gateway_host=GW_HOST, agenpaz_host=AP_HOST, require_provision=True) == []
    assert vc.url_map(m, gateway_host=GW_HOST, agenpaz_host=AP_HOST)            # routed while verify thinks not deployed
    expr = next(c for c in calls if c[2:6] == ["compute", "security-policies", "rules", "create"])
    expr = next(a for a in expr if a.startswith("--expression=")).split("=", 1)[1]
    pol = _good_armor()
    pol["rules"][0]["match"]["expr"]["expression"] = expr
    assert vc.provision_armor(pol, allowed_range=[ALLOWED_RANGE]) == []


def test_verify_url_map_refuses_other_routes_to_provision(tmp_path):
    base = {"defaultUrlRedirect": {"hostRedirect": GW_HOST},
            "hostRules": [{"hosts": [GW_HOST], "pathMatcher": "pm-gateway"}, {"hosts": [AP_HOST], "pathMatcher": "pm-agenpaz"}],
            "pathMatchers": [{"name": "pm-gateway", "defaultService": f"{API}/global/backendServices/sandbox-bes-gateway",
                              "pathRules": [{"paths": ["/_provision/*"], "service": f"{API}/global/backendServices/sandbox-bes-provision"}]},
                             {"name": "pm-agenpaz", "defaultService": f"{API}/global/backendServices/sandbox-bes-agenpaz"}]}
    kw = dict(gateway_host=GW_HOST, agenpaz_host=AP_HOST, require_provision=True)
    assert vc.url_map(base, **kw) == []
    for mutate in [
        lambda m: m["pathMatchers"][0]["pathRules"][0].update(paths=["/_provision/*", "/*"]),
        lambda m: m["pathMatchers"][0]["pathRules"][0].update(paths=["/*"]),
        lambda m: m["pathMatchers"][0].update(defaultService=f"{API}/global/backendServices/sandbox-bes-provision"),
        lambda m: m["pathMatchers"][1].update(pathRules=[{"paths": ["/_provision/*"], "service": f"{API}/global/backendServices/sandbox-bes-provision"}]),
        lambda m: m["pathMatchers"].append({"name": "pm-x", "defaultService": f"{API}/global/backendServices/sandbox-bes-provision"}),
        lambda m: m["hostRules"].append({"hosts": ["evil.example.com"], "pathMatcher": "pm-x"}),
        lambda m: m.update(defaultService=f"{API}/global/backendServices/sandbox-bes-provision"),
        lambda m: m["pathMatchers"][0].update(routeRules=[{"priority": 1}]),
    ]:
        m = json.loads(json.dumps(base))
        mutate(m)
        assert vc.url_map(m, **kw), m
    m = json.loads(json.dumps(base))
    m["pathMatchers"][0].pop("pathRules")
    assert vc.url_map(m, gateway_host=GW_HOST, agenpaz_host=AP_HOST) == []                  # before provision
    assert vc.url_map(m, **kw)                                                              # deployed but not routed


def test_the_lb_prefix_and_armor_name_agree_everywhere():
    lb = (SANDBOX / "setup_sandbox_lb.sh").read_text()
    assert re.search(r"^PREFIX=sandbox$", lb, re.M) and re.search(r"^LB_PREFIX=sandbox ", (SANDBOX / "verify_sandbox.sh").read_text(), re.M)
    assert 'ARMOR="$PREFIX-provision-allow"' in lb and vc.PROVISION_ARMOR == "sandbox-provision-allow"
    assert f"ARMOR_ALLOW_PRIORITY={vc.ARMOR_ALLOW_PRIORITY}" in lb and f"ARMOR_DEFAULT_PRIORITY={vc.ARMOR_DEFAULT_PRIORITY}" in lb
    assert "inIpRange(origin.ip, '$_r')" in lb and '"${ARMOR_EXPR:+$ARMOR_EXPR || }' in lb


# ------------------------------------------------------------------- verify_sandbox.sh end to end
def _verify_fake(tmp_path, *, deployed: bool, fx: dict | None = None):
    names = sorted({l.split("=", 1)[1].strip() for p in (SANDBOX / "secrets").glob("*.list") for l in p.read_text().split()}
                   | {"pivota-db-password"})
    services = ["agenpaz", "gateway"] + (["provision"] if deployed else []) + ["web", "worker"]
    fx = {"armor": _good_armor(), "bes": _good_bes(), "neg": {"networkEndpointType": "SERVERLESS", "cloudRun": {"service": "provision"}},
          "spec": _prov_spec(), "versions": {}, "policies": {}, **(fx or {})}
    um = {"defaultUrlRedirect": {"hostRedirect": GW_HOST},
          "hostRules": [{"hosts": [GW_HOST], "pathMatcher": "pm-gateway"}, {"hosts": [AP_HOST], "pathMatcher": "pm-agenpaz"}],
          "pathMatchers": [{"name": "pm-gateway", "defaultService": f"{API}/global/backendServices/sandbox-bes-gateway"},
                           {"name": "pm-agenpaz", "defaultService": f"{API}/global/backendServices/sandbox-bes-agenpaz"}]}
    if deployed:
        um["pathMatchers"][0]["pathRules"] = [{"paths": ["/_provision/*"], "service": f"{API}/global/backendServices/sandbox-bes-provision"}]
    fx.setdefault("urlmap", um)
    log = tmp_path / "calls.jsonl"
    fake = tmp_path / "gcloud"
    fake.write_text(f"""#!{sys.executable}
import json, sys
a = sys.argv[1:]; fx = json.loads({json.dumps(fx)!r}); services = {services!r}; names = {names!r}
open({str(log)!r}, "a").write(json.dumps(a) + "\\n")
def has(*w): return all(x in a for x in w)
if has("projects", "describe"): print({PN!r}); sys.exit(0)
if has("run", "services", "list"): print("\\n".join(services)); sys.exit(0)
if has("run", "services", "describe"):
    svc = a[a.index("describe") + 1]
    if svc not in services: sys.exit(1)
    if "--format=value(metadata.name)" in a: print(svc); sys.exit(0)
    print(json.dumps(fx["spec"]) if svc == "provision" else "{{}}"); sys.exit(0)
if has("run", "services", "get-iam-policy"):
    print(json.dumps({{"bindings": [{{"role": "roles/run.invoker", "members": ["allUsers"]}}]}})); sys.exit(0)
if has("secrets", "versions", "list"):
    n = fx["versions"].get(a[a.index("list") + 1], 1)
    sys.stdout.write("".join("projects/x/secrets/s/versions/%d\\n" % (i + 1) for i in range(n))); sys.exit(0)
if has("secrets", "list"): print("\\n".join(names)); sys.exit(0)
if has("secrets", "describe"): print("sandbox\\tminted-in-sandbox"); sys.exit(0)
if has("secrets", "get-iam-policy"):
    print(json.dumps(fx["policies"].get(a[a.index("get-iam-policy") + 1], {{}}))); sys.exit(0)
if has("certificate-manager", "certificates", "describe"): print("ACTIVE"); sys.exit(0)
if has("url-maps", "describe"): print(json.dumps(fx["urlmap"])); sys.exit(0)
if has("security-policies", "describe"): print(json.dumps(fx["armor"])); sys.exit(0)
if has("backend-services", "describe"): print(json.dumps(fx["bes"])); sys.exit(0)
if has("network-endpoint-groups", "describe"): print(json.dumps(fx["neg"])); sys.exit(0)
sys.exit(1)
""")
    fake.chmod(0o755)
    return fake


def _verify(tmp_path, group, **kw):
    fake = _verify_fake(tmp_path, **kw)
    res = subprocess.run(["bash", str(SANDBOX / "verify_sandbox.sh"), group], env={**os.environ, "GCLOUD": str(fake)},
                         capture_output=True, text=True, timeout=120)
    out = re.sub(r"\x1b\[[0-9;]*m", "", res.stdout + res.stderr)
    return res, out, [json.loads(l) for l in (tmp_path / "calls.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("deployed", [False, True])
def test_verify_edge_judges_the_provision_lb_once_deployed(tmp_path, deployed):
    res, out, calls = _verify(tmp_path, "edge", deployed=deployed)
    assert res.returncode == 0, out
    assert "ok   url map sandbox-urlmap" in out
    armor = [c for c in calls if "security-policies" in c]
    assert bool(armor) is deployed
    if deployed:
        for want in ("ok   cloud armor sandbox-provision-allow", "ok   backend service sandbox-bes-provision",
                     "ok   NEG sandbox-neg-provision"):
            assert want in out, out


@pytest.mark.parametrize("fx,needle", [
    ({"armor": {**_good_armor(), "rules": _good_armor()["rules"][:1]}}, "no default rule"),
    ({"bes": {**_good_bes(), "securityPolicy": None}}, "security policy is"),
    ({"neg": {"networkEndpointType": "SERVERLESS", "cloudRun": {"service": "gateway"}}}, "not Cloud Run service provision"),
])
def test_verify_edge_fails_on_a_provision_lb_break(tmp_path, fx, needle):
    res, out, _ = _verify(tmp_path, "edge", deployed=True, fx=fx)
    assert res.returncode == 1 and needle in out, out


def test_verify_edge_fails_when_provision_is_routed_before_it_is_deployed(tmp_path):
    res, out, _ = _verify(tmp_path, "edge", deployed=False, fx={"urlmap": {
        "defaultUrlRedirect": {"hostRedirect": GW_HOST},
        "hostRules": [{"hosts": [GW_HOST], "pathMatcher": "pm-gateway"}, {"hosts": [AP_HOST], "pathMatcher": "pm-agenpaz"}],
        "pathMatchers": [{"name": "pm-gateway", "defaultService": f"{API}/global/backendServices/sandbox-bes-gateway",
                          "pathRules": [{"paths": ["/_provision/*"], "service": f"{API}/global/backendServices/sandbox-bes-provision"}]},
                         {"name": "pm-agenpaz", "defaultService": f"{API}/global/backendServices/sandbox-bes-agenpaz"}]}})
    assert res.returncode == 1 and "path rules are" in out, out


@pytest.mark.parametrize("deployed", [False, True])
def test_verify_run_accepts_provision_and_judges_it(tmp_path, deployed):
    res, out, calls = _verify(tmp_path, "run", deployed=deployed)
    assert ("services: agenpaz gateway provision web worker" in out) is deployed, out
    assert ("provision not deployed yet" in out) is (not deployed), out
    judged = [l for l in out.splitlines() if "run provision" in l]
    if deployed:
        assert any(" ok " in f" {l}" and "run provision:" in l for l in judged), out
        assert any("run provision invokers" in l and "ok" in l for l in judged), out
    else:
        assert judged == []


def test_verify_run_fails_a_provision_with_public_ingress(tmp_path):
    res, out, _ = _verify(tmp_path, "run", deployed=True, fx={"spec": _prov_spec(ingress="all")})
    assert "FAIL run provision: ingress is 'all'" in out, out


def _good_secret_policies():
    pol = {}
    for p in (SANDBOX / "secrets").glob("*.list"):
        sa = {"provision": SAP}.get(p.stem)
        for l in p.read_text().split():
            name = l.split("=", 1)[1]
            if sa:
                pol.setdefault(name, {"bindings": []})["bindings"].append(
                    {"role": "roles/secretmanager.secretAccessor", "members": [f"serviceAccount:{sa}"]})
    for name in PROV_SECRETS:
        pol[name]["bindings"].append({"role": "roles/secretmanager.secretVersionAdder", "members": [OPS_M]})
    return pol


def test_verify_secrets_wants_the_ops_adder_on_exactly_the_provision_secrets(tmp_path):
    res, out, _ = _verify(tmp_path, "secrets", deployed=False, fx={"policies": _good_secret_policies()})
    for name in PROV_SECRETS:
        assert [l for l in out.splitlines() if f"secret {name}:" in l and l.lstrip().startswith("ok")], out
    pol = _good_secret_policies()
    pol[PROV_SECRETS[1]]["bindings"].pop()                                       # adder missing
    pol["REAP_API_KEY"] = {"bindings": [{"role": "roles/secretmanager.secretVersionAdder", "members": [OPS_M]}]}
    (tmp_path / "calls.jsonl").unlink()
    res, out, _ = _verify(tmp_path, "secrets", deployed=False, fx={"policies": pol})
    assert f"FAIL secret {PROV_SECRETS[1]}: missing secretVersionAdder {OPS_M}" in out, out
    assert f"FAIL secret REAP_API_KEY: unexpected secretVersionAdder {OPS_M}" in out, out


@pytest.mark.parametrize("deployed", [False, True])
def test_verify_secrets_wants_provision_versions_only_once_it_is_deployed(tmp_path, deployed):
    res, out, _ = _verify(tmp_path, "secrets", deployed=deployed, fx={"versions": {n: 0 for n in PROV_SECRETS}})
    lines = [l for l in out.splitlines() if "has no enabled version" in l and "SANDBOX_PROVISION_" in l]
    assert len(lines) == 2
    assert all(("FAIL" in l) is deployed for l in lines), lines


# ------------------------------------------------------------------- RUNBOOK: the provision order
def test_the_runbook_orders_the_provision_rollout():
    rb = (SANDBOX / "RUNBOOK.md").read_text()
    sec = rb[rb.index("## Provision service"):rb.index("## Steady state")]
    order = ["bootstrap_sandbox.sh secrets", "-v part=all -f provision_role.sql", "Cut `sandbox-rN`",
             "SERVICES=provision infra/gcp/sandbox/deploy_sandbox.sh sandbox-rN", "infra/gcp/sandbox/setup_sandbox_lb.sh",
             "infra/gcp/sandbox/verify_sandbox.sh run"]
    at = [sec.index(o) for o in order]
    assert at == sorted(at), order
    prov = (SANDBOX / "env" / "provision.yaml").read_text()
    for name in ("@@UNFILLED_PROVISION_PUBLIC_KEY_1@@", "@@UNFILLED_REFUSED_LB_IP_DIGESTS@@"):
        assert name in (SANDBOX / "ENV_PROFILE.md").read_text()            # the doc still names the old placeholders
        assert name not in prov                                            # filled at rollout step 5
    assert "-v part=grants" in sec and "SBX_PROVISION_ROLE_VERIFIER" in sec


# --- gcloud releases that print `security-policies describe --format=json` as a ONE-element list ---------------

def test_the_lb_reads_a_policy_described_as_a_one_element_list(tmp_path):
    policy = json.dumps([{"name": "sandbox-provision-allow", "rules": [{"priority": 1000}, {"priority": 2147483647}]}])
    res, calls = _lb(tmp_path, _armor_fake(tmp_path, exists=True, policy=policy))
    assert res.returncode == 0, res.stdout + res.stderr
    assert [c for c in calls if c[2:5] == ["compute", "backend-services", "update"]]
    assert [c for c in calls if "url-maps" in c and "import" in c]


def test_a_one_element_list_with_a_foreign_rule_still_stops_the_run(tmp_path):
    policy = json.dumps([{"rules": [{"priority": 1000}, {"priority": 900}, {"priority": 2147483647}]}])
    res, calls = _lb(tmp_path, _armor_fake(tmp_path, exists=True, policy=policy))
    assert res.returncode == 1 and "priority 900 that this script did not make" in res.stderr, res.stdout + res.stderr
    assert not [c for c in calls if "url-maps" in c and "import" in c]


@pytest.mark.parametrize("policy", ["[]", json.dumps([{"rules": []}, {"rules": []}]), '["x"]', "7"])
def test_an_empty_or_longer_list_or_a_non_object_is_unreadable(tmp_path, policy):
    res, calls = _lb(tmp_path, _armor_fake(tmp_path, exists=True, policy=policy))
    assert res.returncode == 1 and "could not read sandbox-provision-allow" in res.stderr, res.stdout + res.stderr
    assert not [c for c in calls if "url-maps" in c and "import" in c]


def test_verify_armor_reads_a_one_element_list():
    assert vc.provision_armor([_good_armor()], allowed_range=[ALLOWED_RANGE]) == []
    extra = _good_armor()
    extra["rules"].append({"priority": 900, "action": "allow"})
    assert vc.provision_armor([extra], allowed_range=[ALLOWED_RANGE])          # still exact inside the list


@pytest.mark.parametrize("policy", [[], [{}, {}], ["x"], "x", 7])
def test_verify_armor_refuses_other_shapes_without_crashing(policy):
    problems = vc.provision_armor(policy, allowed_range=[ALLOWED_RANGE])
    assert problems and "nothing verified" in problems[0]


@pytest.mark.parametrize("wrap", [False, True])
def test_verify_checks_cli_judges_the_armor_in_either_shape(wrap):
    """The crash seen in the sandbox verify: the CLI fed gcloud's list form."""
    pol = [_good_armor()] if wrap else _good_armor()
    res = subprocess.run([sys.executable, "-I", str(SANDBOX / "verify_checks.py"), "provision-armor", "--project",
                          PROJECT, "--allowed-range", ALLOWED_RANGE, "--label", "armor"],
                         input=json.dumps(pol), capture_output=True, text=True, timeout=60)
    assert res.returncode == 0 and res.stdout.startswith("ok armor:"), res.stdout + res.stderr
