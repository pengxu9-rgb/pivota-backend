"""`python -m jobs.reap_operator`: arguments, apply guards, PII-free lists, preview by default.

SQLite, fake network, the same fixtures as the recovery tests
(tests/test_reap_parked_dispatch_resolution.py, tests/test_reap_agentic_purchase.py). The command
owns no decision logic; these tests pin what it adds: it refuses to apply without its guards,
prints nothing a buyer typed, previews unless told otherwise, and maps outcomes to exit codes.
"""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from db.database import database, IS_POSTGRES
from db import reap_agentic_ledger as ledger
import jobs.reap_operator as op
from test_reap_agentic_purchase import (  # noqa: F401 - autouse fixtures
    _db, _env, _no_network, reap, attribution, _start, _get, CHECKOUT_CREATED,
)
from test_reap_agentic_purchase import _manual_case, manual_attribution  # noqa: F401 - fixture
from test_reap_parked_dispatch_resolution import (
    _parked_unknown, _parked_observed, _audits, PII,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="SQLite arm; the command is dialect-agnostic glue")

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "https://sandbox.api.reap.global"
ENV = {"PIVOTA_ENV": "staging", "REAP_API_BASE_URL": BASE_URL}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _evidence_args(source="verified_reap_support_statement", payload=None, verified=True):
    args = ["--evidence-source", source, "--evidence-reference", "reap_support_case_1",
            "--evidence-observed-at", _now(), "--provider-base-url", BASE_URL]
    if verified:
        args.append("--evidence-verified")
    if payload is not None:
        args += ["--evidence-payload-json", json.dumps(payload)]
    return args


#: What the runbook tells an operator to copy out of a checkout read: these keys and no others.
CLI_PAYLOAD_KEYS = ("id", "status", "orderId", "finalAmount", "amount", "quoteId")


def _cli_payload(evidence):
    """The allowlisted part of a full checkout read (which also carries `nextAction`)."""
    return {k: v for k, v in evidence["payload"].items() if k in CLI_PAYLOAD_KEYS}


def _parked_argv(row, outcome="confirmed_not_created", *extra):
    return ["resolve-parked", "--purchase-id", row["id"], "--dispatch-key", row["checkout_dispatch_key"],
            "--outcome", outcome, "--expected-updated-at", row["updated_at"].isoformat(),
            *_evidence_args(), *extra]


async def _apply_args(env="staging"):
    """The full apply guard set, with THIS test database's real identity."""
    from services.reap_unopened_attempt import database_identity

    return ["--apply", "--operator", "ops_alice", "--expect-env", env,
            "--expect-database", json.dumps(await database_identity())]


async def _run(argv, environ=ENV):
    """What `main` does after parsing, on the fixture's open connection."""
    lines = []
    args = op.parse_args(argv)
    operator = None if args.command.startswith("list-") else op.check_guards(args, environ)
    code = await op.run(args, operator=operator, emit=lines.append)
    return code, [json.loads(line) for line in lines]


@pytest.fixture
def no_db(monkeypatch):
    """`main` must refuse before it connects: any connection attempt fails the test."""
    async def boom(*_a, **_k):
        raise AssertionError("connected to the database before refusing")
    monkeypatch.setattr(op, "_connected", boom)


# ── arguments and guards: refused before any connection ───────────────────────────────────────

@pytest.mark.parametrize("argv", [
    [], ["bogus"], ["list-parked", "--limit", "0"], ["list-needs-human", "--limit", "x"],
    ["resolve-checkout", "--purchase-id", "rp_1"],
    ["resolve-parked", "--purchase-id", "rp_1", "--dispatch-key", "k", "--outcome", "maybe",
     "--expected-updated-at", "2026-10-07T00:00:00+00:00", *_evidence_args()],
    ["resolve-parked", "--purchase-id", "rp_1", "--dispatch-key", "k", "--outcome", "checkout_found",
     "--expected-updated-at", "2026-10-07 00:00:00", *_evidence_args()],
    ["resolve-checkout", "--purchase-id", "rp_1", "--expected-updated-at", "2026-10-07T00:00:00Z",
     *_evidence_args(payload=None)],
    ["retire-unopened", "--agent-id", "a"],
], ids=["none", "unknown", "limit0", "limit_nan", "no_evidence", "bad_outcome", "naive_time",
        "checkout_without_payload", "retire_missing"])
def test_bad_arguments_exit_2_before_connecting(no_db, argv):
    assert op.main(argv, environ=ENV) == op.EXIT_BAD_ARGS


#: A database identity that passes the pre-connect guards (it is compared only after connecting).
SOME_DB = ["--expect-database", '{"dialect": "sqlite", "database": "x"}']
PROD_URL = "https://prod.api.reap.global"


@pytest.mark.parametrize("extra,environ", [
    (["--apply", *SOME_DB], ENV),
    (["--apply", "--operator", "ops_alice", *SOME_DB], ENV),
    (["--apply", "--operator", "ops_alice", "--expect-env", "production", *SOME_DB], ENV),
    (["--apply", "--operator", "ops_alice", "--expect-env", "staging", *SOME_DB], {"REAP_API_BASE_URL": BASE_URL}),
    (["--apply", "--operator", "  ", "--expect-env", "staging", *SOME_DB], ENV),
    (["--expect-env", "production"], ENV),
    ([], {"PIVOTA_ENV": "staging"}),
    (["--apply", "--operator", "ops_alice", "--expect-env", "staging"], ENV),
    (["--apply", "--operator", "ops_alice", "--expect-env", "STAGING", *SOME_DB], ENV),
    (["--apply", "--operator", "ops_alice", "--expect-env", "staging", *SOME_DB],
     {"PIVOTA_ENV": "staging ", "REAP_API_BASE_URL": BASE_URL}),
    (["--expect-env", "Staging"], ENV),
    (["--apply", "--operator", "ops_alice", "--expect-env", "production", *SOME_DB],
     {"PIVOTA_ENV": "production", "REAP_API_BASE_URL": BASE_URL}),
    (["--apply", "--operator", "ops_alice", "--expect-env", "staging", *SOME_DB],
     {"PIVOTA_ENV": "staging", "REAP_API_BASE_URL": PROD_URL}),
    (["--apply", "--operator", "ops_alice", "--expect-env", "staging", *SOME_DB],
     {"PIVOTA_ENV": "staging", "REAP_API_BASE_URL": "https://x.sandbox.api.reap.global"}),
    (["--apply", "--operator", "ops_alice", "--expect-env", "", *SOME_DB], {"REAP_API_BASE_URL": BASE_URL}),
], ids=["no_operator", "no_expect_env", "env_mismatch", "env_unset", "blank_operator", "preview_wrong_env",
        "no_reap_origin", "no_expect_database", "env_case_differs", "env_has_whitespace",
        "preview_env_case_differs", "production_on_sandbox_host", "staging_on_production_host",
        "staging_on_lookalike_host", "empty_expect_env_with_env_unset"])
def test_apply_guards_refuse_with_exit_2(no_db, capsys, request, extra, environ):
    argv = ["resolve-parked", "--purchase-id", "rp_1", "--dispatch-key", "a" * 64, "--outcome",
            "confirmed_not_created", "--expected-updated-at", "2026-10-07T00:00:00+00:00",
            *_evidence_args(), *extra]
    assert op.main(argv, environ=environ) == op.EXIT_BAD_ARGS
    # Refused by the guard the case names, not by an earlier usage error.
    reason = {"no_operator": "requires --operator", "no_expect_env": "requires --expect-env",
              "env_unset": "does not match PIVOTA_ENV", "blank_operator": "requires --operator",
              "no_reap_origin": "REAP_API_BASE_URL is not set", "no_expect_database": "requires --expect-database",
              "production_on_sandbox_host": "is a Reap sandbox host",
              "staging_on_production_host": "must be exactly a Reap sandbox host",
              "staging_on_lookalike_host": "must be exactly a Reap sandbox host",
              "empty_expect_env_with_env_unset": "requires PIVOTA_ENV to be set",
              }.get(request.node.callspec.id, "does not match PIVOTA_ENV")
    assert reason in capsys.readouterr().err


def test_apply_requires_the_evidence_attestation(no_db):
    argv = ["resolve-parked", "--purchase-id", "rp_1", "--dispatch-key", "a" * 64, "--outcome",
            "confirmed_not_created", "--expected-updated-at", "2026-10-07T00:00:00+00:00",
            *_evidence_args(verified=False), "--apply", "--operator", "ops_alice", "--expect-env", "staging",
            *SOME_DB]
    assert op.main(argv, environ=ENV) == op.EXIT_BAD_ARGS


def test_the_guards_pass_and_return_the_operator():
    argv = ["retire-unopened", "--agent-id", "a", "--owner-hash", "b", "--native-key", "c", "--cart-key", "d",
            "--native-request-hash", "e", "--cart-request-hash", "f", "--expected-database-json", "{}",
            "--provenance-json", "{}"]
    assert op.check_guards(op.parse_args(argv), ENV) == op.DRY_RUN_OPERATOR
    applied = op.parse_args(argv + ["--apply", "--operator", "ops_alice", "--expect-env", "staging", *SOME_DB])
    assert op.check_guards(applied, ENV) == "ops_alice"
    # retire-unopened makes no Reap call, so it has no Reap host to check.
    assert op.check_guards(applied, {"PIVOTA_ENV": "staging"}) == "ops_alice"


@pytest.mark.parametrize("environ", [
    {"PIVOTA_ENV": "production", "REAP_API_BASE_URL": PROD_URL},
    {"PIVOTA_ENV": "staging", "REAP_API_BASE_URL": BASE_URL},
    {"PIVOTA_ENV": "staging", "REAP_API_BASE_URL": "https://sg.sandbox.api.reap.global"},
], ids=["production_on_production_host", "staging_on_sandbox", "staging_on_sg_sandbox"])
def test_a_matching_reap_host_posture_passes(environ):
    argv = ["resolve-parked", "--purchase-id", "rp_1", "--dispatch-key", "a" * 64, "--outcome",
            "confirmed_not_created", "--expected-updated-at", "2026-10-07T00:00:00+00:00",
            *_evidence_args(), "--apply", "--operator", "ops_alice", "--expect-env", environ["PIVOTA_ENV"],
            *SOME_DB]
    assert op.check_guards(op.parse_args(argv), environ) == "ops_alice"


def test_an_unexpected_failure_exits_1(monkeypatch):
    async def down(*_a, **_k):
        raise ConnectionRefusedError("database unreachable")
    monkeypatch.setattr(op, "_connected", down)
    assert op.main(["list-parked"], environ=ENV) == op.EXIT_UNEXPECTED


def test_a_crash_names_only_the_exception_type(monkeypatch, capsys, caplog):
    """asyncpg puts the failing row in its message (`DETAIL: Failing row contains (...)`), and that
    row can carry the buyer's email or address: neither the message nor a traceback may be printed."""
    async def crash(*_a, **_k):
        raise RuntimeError('new row violates check constraint\nDETAIL:  Failing row contains '
                           '(rp_1, alice.crash@example.com, {"line1": "900 Brannan St"})')
    monkeypatch.setattr(op, "_connected", crash)
    with caplog.at_level("DEBUG"):
        assert op.main(["list-parked"], environ=ENV) == op.EXIT_UNEXPECTED
    out = capsys.readouterr()
    assert "REAP_OPERATOR_CRASH RuntimeError" in out.err
    printed = out.out + out.err + caplog.text
    for leaked in ("alice.crash@example.com", "DETAIL", "900 Brannan St", "Traceback"):
        assert leaked not in printed, leaked
    assert all(r.exc_info is None for r in caplog.records)


def test_the_module_runs_as_a_module():
    proc = subprocess.run([sys.executable, "-m", "jobs.reap_operator", "--help"], cwd=ROOT,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    for command in ("list-needs-human", "list-parked", "resolve-checkout", "resolve-parked", "retire-unopened"):
        assert command in proc.stdout


# ── the lists: read-only, PII-free ────────────────────────────────────────────────────────────

def _no_pii(lines):
    text = json.dumps(lines)
    for value in PII:
        assert value not in text, value
    for key in ("buyer_email", "shipping_address", "offer_code", "buyer_ref", "hosted_url", "cart_url"):
        assert key not in text, key


async def test_list_needs_human_names_both_cohorts_without_pii(reap):
    parked, _ = await _parked_unknown(reap)
    classified = await _start(buyer_ref="bref_classified")
    await database.execute("UPDATE reap_agentic_purchases SET state='processing', reap_checkout_id='chk_classified',"
                           " last_error_code='checkout_unresolvable:3:reap_status_404' WHERE id=:id", {"id": classified})
    await _start(buyer_ref="bref_bystander")  # an ordinary purchase is not listed
    before = {pid: await _get(pid) for pid in (parked, classified)}
    assert (await _get(parked))["buyer_email"]  # the parked row still holds contact: never printed
    reap.calls.clear()
    code, lines = await _run(["list-needs-human"])
    assert code == op.EXIT_OK
    assert len(lines) == await ledger.count_checkout_needs_human() == 2
    by_id = {line["purchase_id"]: line for line in lines}
    assert set(by_id) == {parked, classified}
    assert by_id[parked]["cohort"] == "parked_create" and by_id[parked]["has_dispatch_key"] is True
    assert by_id[parked]["checkout_dispatch_state"] == "dispatch_started"
    assert by_id[classified]["cohort"] == "checkout_unresolvable"
    assert by_id[classified]["reap_checkout_id"] == before[classified]["reap_checkout_id"]
    assert by_id[classified]["last_error_code"].startswith("checkout_unresolvable:")
    for line in lines:
        assert set(line) == {"purchase_id", "state", "cohort", "last_error_code", "checkout_dispatch_state",
                             "has_dispatch_key", "reap_checkout_id", "claimed", "age_seconds",
                             "state_age_seconds", "updated_at"}
        assert isinstance(line["age_seconds"], int) and line["age_seconds"] >= 0
    _no_pii(lines)
    assert {pid: await _get(pid) for pid in before} == before and reap.calls == []


async def test_list_parked_is_the_services_listing_through_an_allowlist(reap):
    pid, row = await _parked_observed()
    reap.calls.clear()
    code, lines = await _run(["list-parked", "--limit", "5"])
    assert code == op.EXIT_OK
    [line] = lines
    assert set(line) == set(op._PARKED_KEYS) | {"has_dispatch_key"}
    assert line["purchase_id"] == pid and line["dispatch_key"] == row["checkout_dispatch_key"]
    assert line["observed_checkout_ids"] == [CHECKOUT_CREATED["id"]]
    _no_pii(lines)
    assert await _get(pid) == row and reap.calls == []


# ── the decisions: preview by default, guarded apply, service refusals exit 3 ─────────────────

async def test_resolve_parked_previews_by_default_then_applies_with_the_guards(reap):
    pid, row = await _parked_unknown(reap)
    _, [listed] = await _run(["list-parked"])
    reap.calls.clear()
    # The operator's workflow: updated_at exactly as the list printed it.
    argv = ["resolve-parked", "--purchase-id", pid, "--dispatch-key", listed["dispatch_key"],
            "--outcome", "confirmed_not_created", "--expected-updated-at", listed["updated_at"],
            *_evidence_args()]
    code, [preview] = await _run(argv)
    assert code == op.EXIT_OK
    assert preview == {"status": "eligible", "outcome": "confirmed_not_created", "state": "quoting",
                       "proposed_state": "quoting", "dry_run": True}
    assert await _get(pid) == row and await _audits(pid) == []
    code, [result] = await _run(argv + await _apply_args())
    assert code == op.EXIT_OK
    assert result == {"status": "resolved", "outcome": "confirmed_not_created", "state": "quoting", "dry_run": False}
    [audit] = await _audits(pid)
    assert audit["operator_ref"] == "ops_alice"
    assert (await _get(pid))["checkout_dispatch_key"] is None
    assert reap.calls == []


async def test_a_service_refusal_exits_3_and_prints_its_reason(reap):
    pid, row = await _parked_unknown(reap, settled=False)
    reap.calls.clear()
    code, [line] = await _run(_parked_argv(row))
    assert code == op.EXIT_REFUSED
    assert line == {"status": "refused", "reason": "dispatch_may_still_be_in_flight",
                    "command": "resolve-parked", "dry_run": True}
    code, [line] = await _run(_parked_argv(row, "confirmed_not_created", *await _apply_args()))
    assert code == op.EXIT_REFUSED and line["dry_run"] is False
    assert await _get(pid) == row and await _audits(pid) == [] and reap.calls == []


async def test_resolve_checkout_previews_then_applies(reap, attribution):
    pid, row, evidence = await _manual_case(status="FAILED")
    argv = ["resolve-checkout", "--purchase-id", pid, "--expected-updated-at", row["updated_at"].isoformat(),
            *_evidence_args(source="authenticated_reap_checkout_read", payload=_cli_payload(evidence))]
    reap.calls.clear()
    code, [preview] = await _run(argv)
    assert code == op.EXIT_OK and preview["status"] == "eligible" and preview["dry_run"] is True
    assert await _get(pid) == row
    assert await database.fetch_val("SELECT count(*) FROM reap_checkout_manual_resolution_audit") == 0
    code, [result] = await _run(argv + await _apply_args())
    assert code == op.EXIT_OK and result == {"status": "resolved", "state": "failed", "dry_run": False}
    assert await database.fetch_val("SELECT operator_ref FROM reap_checkout_manual_resolution_audit") == "ops_alice"
    assert reap.calls == []


async def test_resolve_checkout_with_another_environments_origin_is_refused(reap):
    pid, row, evidence = await _manual_case(status="FAILED")
    argv = ["resolve-checkout", "--purchase-id", pid, "--expected-updated-at", row["updated_at"].isoformat(),
            "--evidence-source", "authenticated_reap_checkout_read", "--evidence-reference", "r1",
            "--evidence-observed-at", _now(), "--provider-base-url", "https://api.reap.global",
            "--evidence-verified", "--evidence-payload-json", json.dumps(_cli_payload(evidence))]
    code, [line] = await _run(argv)
    assert code == op.EXIT_REFUSED and line["reason"].startswith("evidence_provider_origin")
    assert await _get(pid) == row


async def test_retire_unopened_previews_by_default():
    from services.reap_unopened_attempt import database_identity

    provenance = {key: True for key in ("original_authority_verified", "owner_lineage_verified",
                                        "historical_ledgers_reconciled", "atomic_producers_verified",
                                        "history_retention_verified", "no_provider_handoff_verified")}
    provenance.update(evidence_sha256="e" * 64, checked_at=_now())
    argv = ["retire-unopened", "--agent-id", "agent_1", "--owner-hash", "a" * 64,
            "--native-key", "ucp-reap-v1-" + "1" * 48, "--cart-key", "ucp-reap-v1-" + "2" * 48,
            "--native-request-hash", "h2:" + "b" * 61, "--cart-request-hash", "h2:" + "c" * 61,
            "--expected-database-json", json.dumps(await database_identity()),
            "--provenance-json", json.dumps(provenance)]
    code, [preview] = await _run(argv)
    assert code == op.EXIT_OK and preview == {"status": "eligible", "dry_run": True, "fences": 2}
    # A preview writes neither fence (scoped to these keys: earlier tests in a session leave theirs).
    assert await database.fetch_val(
        "SELECT count(*) FROM reap_agentic_purchase_keys WHERE idempotency_key IN (:a, :b)",
        {"a": "ucp-reap-v1-" + "1" * 48, "b": "ucp-reap-v1-" + "2" * 48}) == 0
    stale = dict(provenance, checked_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
    code, [line] = await _run(argv[:-1] + [json.dumps(stale)])
    assert code == op.EXIT_REFUSED and line["reason"] == "evidence_stale"


async def test_an_unusable_configured_reap_origin_is_a_precondition_not_a_crash(reap, monkeypatch):
    pid, row = await _parked_unknown(reap)
    monkeypatch.setenv("REAP_API_BASE_URL", "https://not-reap.example")
    code, [line] = await _run(_parked_argv(row))
    assert code == op.EXIT_BAD_ARGS and line["reason"] == "reap_origin_unconfigured"
    assert await _get(pid) == row


def test_the_runbook_invocation_matches_the_parser():
    import re

    runbook = (ROOT / "docs" / "runbooks" / "reap_agentic_purchase.md").read_text(encoding="utf-8")
    section = runbook.split("### Running the operator decisions", 1)[1].split("\n### ", 1)[0]
    assert "scripts/ops/run_oneoff_job.sh -m jobs.reap_operator list-parked" in section
    assert "REAP_API_BASE_URL" in section and "PIVOTA_ENV=production" in section
    assert "--apply --expect-env production" in section
    assert "--expect-database '{\"dialect\":\"postgres\"" in section
    assert "database_identity_mismatch" in section and "REAP_SANDBOX_HOSTS" in section
    # A resolve-* preview needs the attestation too (the service refuses unverified evidence).
    flat = " ".join(section.split())
    assert "preview **also needs `--evidence-verified`**" in flat and "`authoritative_evidence_required` (exit 3)" in flat
    doc = " ".join(op.__doc__.split())
    assert "preview ALSO needs `--evidence-verified`" in doc and "`authoritative_evidence_required` (exit 3)" in doc
    parser = op.build_parser()
    subcommands = set(parser._subparsers._group_actions[0].choices)
    named = set(re.findall(r"`(list-[a-z-]+|resolve-[a-z]+|retire-[a-z]+)", section))
    assert named == subcommands
    flags = set(re.findall(r"(--[a-z][a-z-]+)", section))
    known = {o for sub in parser._subparsers._group_actions[0].choices.values()
             for a in sub._actions for o in a.option_strings}
    assert flags <= known, sorted(flags - known)
    assert "no admin HTTP route or executable operator CLI" not in runbook
    script = (ROOT / "scripts" / "ops" / "run_oneoff_job.sh").read_text(encoding="utf-8")
    assert 'ENV_VARS="${ENV_VARS:-PIVOTA_ENV=production,DB_STATEMENT_TIMEOUT_SECONDS=30,DB_COMMAND_TIMEOUT_SECONDS=600}"' in script


# ── the database identity: checked against the SERVER after connecting, on every apply ─────────

def _retire_argv(identity, provenance_checked_at=None):
    provenance = {key: True for key in ("original_authority_verified", "owner_lineage_verified",
                                        "historical_ledgers_reconciled", "atomic_producers_verified",
                                        "history_retention_verified", "no_provider_handoff_verified")}
    provenance.update(evidence_sha256="e" * 64, checked_at=provenance_checked_at or _now())
    return ["retire-unopened", "--agent-id", "agent_1", "--owner-hash", "a" * 64,
            "--native-key", "ucp-reap-v1-" + "3" * 48, "--cart-key", "ucp-reap-v1-" + "4" * 48,
            "--native-request-hash", "h2:" + "b" * 61, "--cart-request-hash", "h2:" + "c" * 61,
            "--expected-database-json", json.dumps(identity), "--provenance-json", json.dumps(provenance)]


@pytest.mark.parametrize("command", ["resolve-checkout", "resolve-parked", "retire-unopened"])
async def test_apply_against_another_database_is_refused_before_the_service(reap, attribution, command):
    from services.reap_unopened_attempt import database_identity

    identity = await database_identity()
    if command == "resolve-checkout":
        pid, row, evidence = await _manual_case(status="FAILED")
        argv = ["resolve-checkout", "--purchase-id", pid, "--expected-updated-at", row["updated_at"].isoformat(),
                *_evidence_args(source="authenticated_reap_checkout_read", payload=_cli_payload(evidence))]
    elif command == "resolve-parked":
        pid, row = await _parked_unknown(reap)
        argv = _parked_argv(row)
    else:
        pid, row, argv = None, None, _retire_argv(identity)
    reap.calls.clear()
    wrong = dict(identity, database="some_other_database")
    guards = ["--apply", "--operator", "ops_alice", "--expect-env", "staging"]
    code, [line] = await _run(argv + guards + ["--expect-database", json.dumps(wrong)])
    assert code == op.EXIT_BAD_ARGS
    assert line == {"status": "refused", "reason": "database_identity_mismatch", "fields": ["database"],
                    "command": command, "dry_run": False}
    assert "some_other_database" not in json.dumps(line)
    if pid is not None:
        assert await _get(pid) == row
    assert await database.fetch_val("SELECT count(*) FROM reap_checkout_manual_resolution_audit") == 0
    assert await database.fetch_val(
        "SELECT count(*) FROM reap_agentic_purchase_keys WHERE idempotency_key IN (:a, :b)",
        {"a": "ucp-reap-v1-" + "3" * 48, "b": "ucp-reap-v1-" + "4" * 48}) == 0
    assert reap.calls == []
    # A preview is not compared: it writes nothing, and it is how the identity is first reviewed.
    code, _ = await _run(argv + ["--expect-database", json.dumps(wrong)])
    assert code in (op.EXIT_OK, op.EXIT_REFUSED)


PG_IDENTITY = {"dialect": "postgres", "database": "pivota", "host": "10.0.0.5", "schema": "public"}


@pytest.mark.parametrize("field,value", [("host", "10.0.0.6"), ("schema", "restored_copy")])
async def test_apply_refuses_an_identity_that_differs_only_in_host_or_schema(monkeypatch, field, value):
    """Same database name on another server, or another schema of it, is another database."""
    import services.reap_unopened_attempt as unopened

    served = dict(PG_IDENTITY, **{field: value})

    async def identity():
        return served
    monkeypatch.setattr(unopened, "database_identity", identity)
    argv = ["resolve-parked", "--purchase-id", "rp_1", "--dispatch-key", "a" * 64, "--outcome",
            "confirmed_not_created", "--expected-updated-at", "2026-10-07T00:00:00+00:00", *_evidence_args(),
            "--apply", "--operator", "ops_alice", "--expect-env", "staging",
            "--expect-database", json.dumps(PG_IDENTITY)]
    code, [line] = await _run(argv)
    assert code == op.EXIT_BAD_ARGS
    assert line == {"status": "refused", "reason": "database_identity_mismatch", "fields": [field],
                    "command": "resolve-parked", "dry_run": False}
    assert value not in json.dumps(line)
    served = dict(PG_IDENTITY)
    assert await op.check_database(op.parse_args(argv)) is None


# ── the evidence payload: allowlisted keys only, because job arguments reach the audit log ─────

SECRET_URL = "https://pay.reap.example/hosted/tok_SECRET123"
SECRET_EMAIL = "alice.buyer@example.com"


@pytest.mark.parametrize("payload", [
    {"id": "chk_1", "status": "FAILED", "nextAction": {"type": "REDIRECT", "url": SECRET_URL}},
    {"id": "chk_1", "status": "FAILED", "buyer": {"email": SECRET_EMAIL}},
    {"id": "chk_1", "status": "FAILED", "redirectUrl": SECRET_URL},
    {"id": "chk_1", "status": "COMPLETED", "orderId": "ord_1",
     "finalAmount": {"amount": 45, "currency": "USD", "billingEmail": SECRET_EMAIL}},
    {"id": "chk_1", "status": "COMPLETED", "orderId": "ord_1", "amount": {"amount": {"u": SECRET_URL}}},
    {"id": {"href": SECRET_URL}, "status": "FAILED"},
    {"id": "chk_1", "status": "FAILED", SECRET_URL: 1},
], ids=["next_action_url", "buyer_email", "url_key", "money_extra_key", "money_nested", "non_string_id",
        "url_as_key"])
@pytest.mark.parametrize("command", ["resolve-checkout", "resolve-parked"])
def test_a_payload_key_outside_the_allowlist_is_refused_without_echoing_it(no_db, capsys, command, payload):
    argv = [command, "--purchase-id", "rp_1", "--expected-updated-at", "2026-10-07T00:00:00+00:00",
            *_evidence_args(source="authenticated_reap_checkout_read", payload=payload)]
    if command == "resolve-parked":
        argv += ["--dispatch-key", "a" * 64, "--outcome", "checkout_found"]
    assert op.main(argv, environ=ENV) == op.EXIT_BAD_ARGS
    out = capsys.readouterr()
    assert "evidence-payload-json" in out.err
    for secret in (SECRET_URL, SECRET_EMAIL, "tok_SECRET123"):
        assert secret not in out.err and secret not in out.out


def test_an_allowlisted_payload_is_accepted_as_given():
    payload = {"id": "chk_1", "status": "COMPLETED", "orderId": "ord_1",
               "finalAmount": {"amount": "45.00", "currency": "USD"}, "amount": {"amount": 45, "currency": "USD"},
               "quoteId": "q_1"}
    assert set(payload) == set(CLI_PAYLOAD_KEYS)
    args = op.parse_args(["resolve-checkout", "--purchase-id", "rp_1", "--expected-updated-at",
                          "2026-10-07T00:00:00+00:00",
                          *_evidence_args(source="authenticated_reap_checkout_read", payload=payload)])
    assert args.evidence_payload_json == payload
    assert op._evidence(args)["payload"] == payload


def test_the_runbook_names_exactly_the_payload_keys():
    runbook = (ROOT / "docs" / "runbooks" / "reap_agentic_purchase.md").read_text(encoding="utf-8")
    section = " ".join(runbook.split("### Running the operator decisions", 1)[1].split("\n### ", 1)[0].split())
    for key in CLI_PAYLOAD_KEYS:
        assert f"`{key}`" in section, key
    assert "never a URL" in section and "nextAction" in section


# ── a preview is a preview: never verified by the command, never applied ──────────────────────

@pytest.mark.parametrize("command", ["resolve-checkout", "resolve-parked"])
async def test_a_preview_without_the_attestation_is_refused_by_the_service_as_unverified(reap, attribution, command):
    """The command passes `authoritative_verified` exactly as the operator attested it, never
    True on its own, so a resolve-* preview without --evidence-verified is the service's
    `authoritative_evidence_required` (exit 3) and writes nothing."""
    if command == "resolve-checkout":
        pid, row, evidence = await _manual_case(status="FAILED")
        argv = ["resolve-checkout", "--purchase-id", pid, "--expected-updated-at", row["updated_at"].isoformat(),
                *_evidence_args(source="authenticated_reap_checkout_read", payload=_cli_payload(evidence),
                                verified=False)]
    else:
        pid, row = await _parked_unknown(reap)
        argv = ["resolve-parked", "--purchase-id", pid, "--dispatch-key", row["checkout_dispatch_key"],
                "--outcome", "confirmed_not_created", "--expected-updated-at", row["updated_at"].isoformat(),
                *_evidence_args(verified=False)]
    reap.calls.clear()
    code, [line] = await _run(argv)
    assert code == op.EXIT_REFUSED
    assert line == {"status": "refused", "reason": "authoritative_evidence_required",
                    "command": command, "dry_run": True}
    assert await _get(pid) == row and await _audits(pid) == []
    assert await database.fetch_val("SELECT count(*) FROM reap_checkout_manual_resolution_audit") == 0
    assert reap.calls == [] and attribution.calls == []


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize("command", ["resolve-checkout", "resolve-parked", "retire-unopened"])
async def test_what_the_command_hands_the_service(monkeypatch, command, verified):
    """Without --apply: dry_run is the boolean True and the attestation is exactly the flag.
    With --apply: dry_run is the boolean False. Nothing else turns a preview into a write."""
    import services.reap_checkout_recovery as recovery
    import services.reap_unopened_attempt as retirement
    from services.reap_unopened_attempt import database_identity

    calls = []

    async def spy(*args, **kwargs):
        calls.append(kwargs)
        return {"status": "eligible", "dry_run": kwargs["dry_run"]}

    monkeypatch.setattr(recovery, "resolve_checkout_manually", spy)
    monkeypatch.setattr(recovery, "resolve_parked_dispatch", spy)
    monkeypatch.setattr(retirement, "retire_unopened_attempt", spy)
    if command == "resolve-checkout":
        argv = ["resolve-checkout", "--purchase-id", "rp_1", "--expected-updated-at", "2026-10-07T00:00:00+00:00",
                *_evidence_args(source="authenticated_reap_checkout_read",
                                payload={"id": "chk_1", "status": "FAILED"}, verified=verified)]
    elif command == "resolve-parked":
        argv = ["resolve-parked", "--purchase-id", "rp_1", "--dispatch-key", "a" * 64, "--outcome",
                "confirmed_not_created", "--expected-updated-at", "2026-10-07T00:00:00+00:00",
                *_evidence_args(verified=verified)]
    else:
        argv = _retire_argv(await database_identity())
    code, _ = await _run(argv)
    assert code == op.EXIT_OK
    [preview] = calls
    assert preview["dry_run"] is True
    if command != "retire-unopened":
        assert preview["evidence"]["authoritative_verified"] is verified
    if command != "retire-unopened" and not verified:
        with pytest.raises(op.Refused):  # an apply without the attestation never reaches the service
            await _run(argv + await _apply_args())
        assert len(calls) == 1
        return
    code, _ = await _run(argv + await _apply_args())
    assert code == op.EXIT_OK
    assert calls[1]["dry_run"] is False


# ── a COMPLETED resolution through the command: the service's order and amount rules hold ─────

@pytest.mark.parametrize("defect,change", [
    ("no_order", lambda p: p.pop("orderId")),
    ("order_not_a_string", lambda p: p.update(orderId=12345)),
    ("no_amount", lambda p: p.pop("finalAmount")),
    ("amount_differs", lambda p: p.update(finalAmount={"amount": 100, "currency": "USD"})),
    ("currency_differs", lambda p: p.update(finalAmount={"amount": 45, "currency": "SGD"})),
], ids=lambda v: v if isinstance(v, str) else "")
async def test_a_completed_resolution_needs_the_order_and_the_quoted_amount(reap, manual_attribution, defect, change):
    pid, row, evidence = await _manual_case(status="COMPLETED")
    payload = _cli_payload(evidence)
    change(payload)
    argv = ["resolve-checkout", "--purchase-id", pid, "--expected-updated-at", row["updated_at"].isoformat(),
            *_evidence_args(source="authenticated_reap_checkout_read", payload=payload)]
    reap.calls.clear()
    if defect == "order_not_a_string":
        # Refused by the command's own payload check before the service: still never resolved.
        assert op.main(argv, environ=ENV) == op.EXIT_BAD_ARGS
    else:
        for extra in ([], await _apply_args()):
            code, [line] = await _run(argv + extra)
            assert code == op.EXIT_REFUSED and line["reason"] == "completed_value_or_order_unverified", line
    assert await _get(pid) == row
    assert await database.fetch_val("SELECT count(*) FROM reap_checkout_manual_resolution_audit") == 0
    assert reap.calls == [] and manual_attribution.calls == []


async def test_a_completed_resolution_previews_then_applies(reap, manual_attribution):
    pid, row, evidence = await _manual_case(status="COMPLETED")
    payload = _cli_payload(evidence)
    assert set(payload) == {"id", "status", "orderId", "finalAmount"}
    argv = ["resolve-checkout", "--purchase-id", pid, "--expected-updated-at", row["updated_at"].isoformat(),
            *_evidence_args(source="authenticated_reap_checkout_read", payload=payload), "--operator", "ops_alice"]
    reap.calls.clear()
    code, [preview] = await _run(argv)
    assert code == op.EXIT_OK
    assert preview == {"status": "eligible", "state": row["state"], "proposed_state": "completed", "dry_run": True}
    assert await _get(pid) == row and manual_attribution.calls == []
    assert await database.fetch_val("SELECT count(*) FROM reap_checkout_manual_resolution_audit") == 0
    code, [result] = await _run(argv + await _apply_args())
    assert code == op.EXIT_OK and result == {"status": "resolved", "state": "completed", "dry_run": False}
    done = await _get(pid)
    assert done["state"] == "completed" and done["reap_order_id"] == payload["orderId"]
    assert done["buyer_email"] is None and done["claimed_by"] is None
    audit = await database.fetch_one("SELECT * FROM reap_checkout_manual_resolution_audit WHERE purchase_id=:id",
                                     {"id": pid})
    assert audit["operator_ref"] == "ops_alice" and audit["resolved_state"] == "completed"
    assert audit["provider_status"] == "COMPLETED"
    assert len(manual_attribution.calls) == 1 and reap.calls == []
    # An exact replay through the command is read-only.
    code, [replay] = await _run(argv + await _apply_args())
    assert code == op.EXIT_OK and replay["status"] == "already_resolved" and await _get(pid) == done
