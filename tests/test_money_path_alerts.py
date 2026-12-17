"""Alert lines (utils/money_alerts) and the alert DEFINITIONS that page on them (FIX_PLAN R-03).

Two things are pinned, the same way tests/test_reap_rail_alerts.py pins the Reap poller's alerts:

  THE LINE FORMAT. utils/money_alerts renders the lines; emit() is read off the "pivota" logger's
  own stream under production's logging state. The producer itself (the protocol-directory
  freshness check) is driven in tests/test_freshness_directory_check.py.

  THE FILTERS ARE THE DEFINITION FILE'S. infra/gcp/monitoring/money_path_alerts.json is loaded and
  each metric's filter is EVALUATED (the whole expression) against those lines.

    .venv/bin/python -m pytest tests/test_money_path_alerts.py
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from utils import money_alerts  # noqa: E402

from test_reap_rail_alerts import matches, worker_log  # noqa: E402

DEFS_PATH = ROOT / "infra" / "gcp" / "monitoring" / "money_path_alerts.json"
APPLY = ROOT / "infra" / "gcp" / "apply_money_path_alerts.sh"


@pytest.fixture(scope="module")
def defs():
    return json.loads(DEFS_PATH.read_text(encoding="utf-8"))


def _metric(defs, name):
    return next(m["filter"] for m in defs["log_metrics"] if m["name"] == name)


def _entry(line, service="web"):
    return {"resource.type": "cloud_run_revision", "resource.labels.service_name": service, "textPayload": line}


def _hits(defs, line):
    return sorted(m["name"] for m in defs["log_metrics"] if matches(m["filter"], _entry(line)))


def _alerts(lines):
    return [line for line in lines if "money_alert: " in line]


# ── the helper ─────────────────────────────────────────────────────────────────────────────────


def test_a_line_is_compact_sorted_json_after_the_prefix():
    line = money_alerts.render("freshness_directory_past_limit", status="stale", domain="shop-a.example",
                               age_seconds=259201, limit_seconds=259200, market="US", clock="card_fact")
    assert line == (
        'money_alert: {"age_seconds":259201,"clock":"card_fact","domain":"shop-a.example",'
        '"event":"freshness_directory_past_limit","limit_seconds":259200,"market":"US","status":"stale"}')


def test_emit_writes_the_rendered_line_through_the_pivota_logger_at_its_level():
    with worker_log() as lines:
        money_alerts.emit("freshness_directory_past_limit", level="warning", status="missing", age_seconds=None)
    [line] = lines
    assert " WARNING - " in line
    assert line.endswith('money_alert: {"age_seconds":null,"event":"freshness_directory_past_limit","status":"missing"}')


@pytest.mark.parametrize("bad", ["email", "buyer_email", "shipping_address", "Event", "event", "a-b", "x" * 49])
def test_contact_keys_and_bad_names_are_refused(bad):
    with pytest.raises(ValueError):
        money_alerts.render("freshness_directory_past_limit", **{bad: "v"})


def test_an_unknown_event_is_refused_and_emit_never_raises():
    with pytest.raises(ValueError):
        money_alerts.render("not_an_event")
    with worker_log() as lines:
        money_alerts.emit("not_an_event", email="someone@example.com")
    assert lines and all("someone@example.com" not in line for line in lines)
    assert any("render failed" in line for line in lines)


def test_values_are_scalars_without_control_characters_and_bounded():
    line = money_alerts.render("freshness_directory_past_limit", reason="a\nb\x00c" + "z" * 500, obj={"k": 1})
    body = json.loads(line[len(money_alerts.PREFIX):])
    assert body["reason"].startswith("abc") and len(body["reason"]) == money_alerts.MAX_TEXT
    assert body["obj"] == "{'k': 1}"[: money_alerts.MAX_TEXT]


# ── the definitions ────────────────────────────────────────────────────────────────────────────


def test_every_event_has_exactly_the_metric_meant_for_it(defs):
    expected = {
        "freshness_directory_past_limit": ["freshness_directory_past_limit"],
        "shop_pay_completing_held_long": ["shop_pay_completing_held_long"],
        "shop_pay_completed_amount_mismatch": ["shop_pay_completed_amount_mismatch"],
        "shop_pay_complete_stopped": ["shop_pay_complete_stopped"],
        "vic_recovery_stale_unknown": ["vic_recovery_stale_unknown"],
        "vic_recovery_unresolved": ["vic_recovery_unresolved"],
        "vic_recovery_old_challenge": ["vic_recovery_old_challenge"],
        "vic_recovery_unavailable": ["vic_recovery_unavailable"],
    }
    for event, metrics in expected.items():
        assert _hits(defs, "[ts] ERROR - " + money_alerts.render(event, x=1)) == metrics, event
    stale = "[ts] WARNING - " + money_alerts.render("freshness_directory_past_limit", status="stale")
    assert _hits(defs, stale) == ["freshness_directory_past_limit"]
    missing = "[ts] WARNING - " + money_alerts.render("freshness_directory_past_limit", status="missing")
    assert _hits(defs, missing) == ["freshness_directory_missing", "freshness_directory_past_limit"]
    beat = '[ts] INFO - freshness_directory_check: {"fresh":1,"missing":0,"negative":0,"pairs":1}'
    assert _hits(defs, beat) == ["freshness_directory_check_heartbeat"]
    down = '[ts] WARNING - freshness_directory_check_unavailable: {"pairs":null,"reason":"read_failed","unavailable":1}'
    assert _hits(defs, down) == ["freshness_directory_check_unavailable"], "an unavailable tick is no heartbeat"
    purge = '[ts] INFO - a2a_rail_contact_purge: {"batches":1,"contact_purged":0}'
    assert _hits(defs, purge) == ["a2a_rail_contact_purge_heartbeat"]
    failed = "[ts] WARNING - a2a_rail_contact_purge: heartbeat write failed error_type=RuntimeError"
    assert _hits(defs, failed) == [], "a run that could not stamp is no heartbeat"
    beat = '[ts] INFO - vic_recovery: {"old_challenge":0,"purged_links":0,"read":{},"stale_unknown":0,"unresolved":0}'
    assert _hits(defs, beat) == ["vic_recovery_heartbeat"]
    assert set(expected) == set(money_alerts.EVENTS)


def test_the_file_holds_only_the_directory_freshness_contact_purge_and_shop_pay_definitions(defs):
    assert sorted(m["name"] for m in defs["log_metrics"]) == [
        "a2a_rail_contact_purge_heartbeat",
        "freshness_directory_check_heartbeat", "freshness_directory_check_unavailable",
        "freshness_directory_missing", "freshness_directory_past_limit",
        "shop_pay_complete_stopped", "shop_pay_completed_amount_mismatch", "shop_pay_completing_held_long",
        "vic_recovery_heartbeat", "vic_recovery_old_challenge", "vic_recovery_stale_unknown",
        "vic_recovery_unavailable", "vic_recovery_unresolved"]
    assert sorted(p["displayName"] for p in defs["alert_policies"]) == [
        "prod: A2A contact purge went silent",
        "prod: Shop Pay complete held too long", "prod: Shop Pay completed amount differs from the tap",
        "prod: Shop Pay completes stopped",
        "prod: directory freshness check cannot read its population", "prod: directory freshness check went silent",
        "prod: directory merchant fact past its limit",
        "prod: reusable Visa challenge too old to settle", "prod: reusable Visa hold unknown over 30 minutes",
        "prod: reusable Visa journal row unresolved", "prod: reusable Visa recovery cannot run",
        "prod: reusable Visa recovery went silent"]


def test_the_contact_purge_policy_fires_when_the_create_route_closes(defs):
    """Silent for 50 min = the create route's purge window (CONTACT_PURGE_HEARTBEAT_MAX_AGE_SECONDS):
    the page and the closed rail start together. Present in the 24 h before, so it pages on a stop."""
    import db.a2a_rail_ledger as ledger

    [policy] = [p for p in defs["alert_policies"] if p["displayName"] == "prod: A2A contact purge went silent"]
    [condition] = policy["conditions"]
    query = condition["conditionPrometheusQueryLanguage"]["query"]
    metric = "logging_googleapis_com:user_a2a_rail_contact_purge_heartbeat"
    assert query.count(metric) == 2
    assert "[23h10m] offset 50m" in query and "[50m]" in query and " unless " in query
    assert ledger.CONTACT_PURGE_HEARTBEAT_MAX_AGE_SECONDS == 50 * 60


def test_an_unrelated_line_feeds_no_metric(defs):
    for line in ("[ts] INFO - reap_agentic_poll: PollReport(errors=0)",
                 "[ts] ERROR - merchant_order_gap: 1 paid order(s)",
                 "event stuck_paid_orders mentioned in prose"):
        assert _hits(defs, line) == []


def test_every_policy_reads_a_defined_metric_and_goes_to_the_channel(defs):
    names = {m["name"] for m in defs["log_metrics"]}
    displays = [p["displayName"] for p in defs["alert_policies"]]
    assert len(displays) == len(set(displays))
    for policy in defs["alert_policies"]:
        assert policy["notificationChannels"] == ["${CHANNEL}"]
        assert policy["displayName"].startswith("prod: ")
        for condition in policy["conditions"]:
            text = json.dumps(condition)
            used = set(re.findall(r"logging\.googleapis\.com/user/([a-z0-9_]+)", text)) | set(
                re.findall(r"logging_googleapis_com:user_([a-z0-9_]+)", text))
            assert used and used <= names, (policy["displayName"], used)
            threshold = condition.get("conditionThreshold")
            if threshold:
                assert threshold["duration"] == "0s", "a log counter writes no points between lines"


def test_the_unavailable_policy_fires_on_two_ticks_in_three_hours(defs):
    """One unreadable tick is a blip; two of the last three is a check that cannot see. `> 1` over a
    3 h sum: `> 0` would page on every blip, and a 1 h window could never hold two hourly ticks."""
    [policy] = [p for p in defs["alert_policies"] if p["displayName"].endswith("cannot read its population")]
    [condition] = policy["conditions"]
    threshold = condition["conditionThreshold"]
    assert (threshold["comparison"], threshold["thresholdValue"], threshold["duration"]) == ("COMPARISON_GT", 1.0, "0s")
    [aggregation] = threshold["aggregations"]
    assert (aggregation["alignmentPeriod"], aggregation["perSeriesAligner"], aggregation["crossSeriesReducer"]) == (
        "10800s", "ALIGN_SUM", "REDUCE_SUM")
    assert "freshness_directory_check_unavailable" in threshold["filter"]
    assert policy["alertStrategy"]["autoClose"] == "10800s"


def test_the_apply_script_parses_and_never_deletes():
    subprocess.run(["bash", "-n", str(APPLY)], check=True)
    source = APPLY.read_text(encoding="utf-8")
    assert "money_path_alerts.json" in source
    assert "DELETE" not in source and "metrics delete" not in source


# ── the apply script, driven with a fake gcloud and curl ─────────────────────────────────────

_FAKE_CURL = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
method = args[args.index("-X") + 1]
body = args[args.index("-d") + 1] if "-d" in args else None
url = args[-1]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"method": method, "url": url, "body": json.loads(body) if body else None}) + "\n")
if method == "GET" and url.endswith("/notificationChannels"):
    print(json.dumps({"notificationChannels": [{"type": "email", "name": "projects/p/notificationChannels/7",
                                                "labels": {"email_address": "ops@example.com"}}]}))
elif method == "GET":
    print(open(os.environ["FAKE_POLICIES"], encoding="utf-8").read())
else:
    print(json.dumps({"name": "projects/p/alertPolicies/new"}))
"""

_FAKE_GCLOUD = """#!/usr/bin/env bash
case "$1 $2" in
  "auth print-access-token") echo fake-token ;;
  *) exit 0 ;;
esac
"""


def _run_apply(tmp_path, env_name, existing):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("curl", _FAKE_CURL), ("gcloud", _FAKE_GCLOUD)):
        (bin_dir / name).write_text(text, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    policies = tmp_path / "policies.json"
    policies.write_text(json.dumps({"alertPolicies": existing}), encoding="utf-8")
    log = tmp_path / "requests.jsonl"
    env = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "HOME": str(tmp_path), "ALERT_EMAIL": "ops@example.com",
           "GCLOUD": str(bin_dir / "gcloud"), "FAKE_LOG": str(log), "FAKE_POLICIES": str(policies)}
    done = subprocess.run(["bash", str(APPLY), env_name], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _writes(requests):
    return [r for r in requests if r["method"] in ("POST", "PATCH")]


def test_staging_policies_are_named_staging_never_prod(tmp_path, defs):
    writes = _writes(_run_apply(tmp_path, "staging", existing=[]))
    assert len(writes) == len(defs["alert_policies"]) and all(w["method"] == "POST" for w in writes)
    for write in writes:
        names = [write["body"]["displayName"]] + [c["displayName"] for c in write["body"]["conditions"]]
        assert all(not n.startswith("prod:") for n in names), names
        assert write["body"]["displayName"].startswith("staging: ")
        assert write["body"]["notificationChannels"] == ["projects/p/notificationChannels/7"]
        assert "pivota-staging" in write["url"]
    assert sorted(w["body"]["displayName"] for w in writes) == sorted(
        "staging:" + p["displayName"][len("prod:"):] for p in defs["alert_policies"])


def test_prod_names_are_unchanged(tmp_path, defs):
    writes = _writes(_run_apply(tmp_path, "prod", existing=[]))
    assert sorted(w["body"]["displayName"] for w in writes) == sorted(p["displayName"] for p in defs["alert_policies"])
    assert all("pivota-prod" in w["url"] for w in writes)


def test_an_update_keeps_the_enabled_value_an_operator_set(tmp_path, defs):
    names = [p["displayName"] for p in defs["alert_policies"]]
    existing = [
        {"name": "projects/pivota-prod/alertPolicies/1", "displayName": names[0], "enabled": False},
        {"name": "projects/pivota-prod/alertPolicies/2", "displayName": names[1], "enabled": True},
    ]
    writes = _writes(_run_apply(tmp_path, "prod", existing=existing))
    by_name = {w["body"]["displayName"]: w for w in writes}
    assert by_name[names[0]]["method"] == "PATCH" and by_name[names[0]]["url"].endswith("/alertPolicies/1")
    assert by_name[names[0]]["body"]["enabled"] is False, "a disabled policy stays disabled"
    assert by_name[names[1]]["method"] == "PATCH" and by_name[names[1]]["body"]["enabled"] is True
    created = [w for w in writes if w["method"] == "POST"]
    assert created and all("enabled" not in w["body"] for w in created), "a new policy takes the API default"
