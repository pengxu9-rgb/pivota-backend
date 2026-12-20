"""Offline fleet-budget contract. No cloud, PostgreSQL or production inputs."""

import itertools
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ops.discovery_fleet_budget import ALLOWANCES, InvalidBudget, evaluate

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "docs/discovery-fleet-example.json"


@pytest.fixture
def plan():
    return json.loads(EXAMPLE.read_text())


def test_example_counts_each_process_caps_the_service_and_keeps_reserves(plan):
    report = evaluate(plan)
    assert report["status"] == "FIT"
    assert report["counted_pools_by_service"] == {
        "web": {"main": 16, "combined": 22},
        "worker": {"main": 2, "combined": 2},
        "gateway": {"main": 12, "combined": 18},
    }
    assert report["counted_main"] == 30
    assert report["counted_pools"] == 42
    assert report["counted_allowances"] == 14
    assert report["headroom_after_allowances"] == 0
    assert report["scenario_shortfall"] == 0


def test_mixed_revisions_match_all_feasible_allocations(plan):
    web = plan["services"]["web"]
    web["revisions"][1]["pools"]["main"]["slots"] = 1
    web["revisions"][1]["pools"]["sync"]["slots"] = 4
    # Per instance, serving takes 4 main and 5 total. Tagged takes 2 main
    # and 10 total. Independent pool maxima cannot be added together.
    for cap in range(1, 8):
        web["service_limit"] = cap
        possible = [(a, b) for a, b in itertools.product(range(4), range(3)) if a + b <= cap]
        expected = {
            "main": max(4 * a + 2 * b for a, b in possible),
            "combined": max(5 * a + 10 * b for a, b in possible),
        }
        web["revisions"].reverse()
        assert evaluate(plan)["counted_pools_by_service"]["web"] == expected


@pytest.mark.parametrize("role", ["main", "pci_kb", "ingredient_reference", "ingredient_signal"])
def test_unknown_placement_is_charged_and_never_passes_even_with_spare_capacity(plan, role):
    pool = plan["services"]["gateway"]["revisions"][0]["pools"][role]
    plan["max_connections"] = 500
    pool["placement"] = "primary"
    confirmed = evaluate(plan)
    assert confirmed["status"] == "FIT"
    pool["placement"] = "unknown"
    report = evaluate(plan)
    assert report["status"] == "HOLD"
    assert report["counted_pools"] == confirmed["counted_pools"]
    assert report["headroom_after_allowances"] is None
    assert role in report["reasons"][0]


def test_unknown_limit_does_not_turn_into_free_capacity(plan):
    plan["services"]["web"]["revisions"][1]["pools"]["sync"]["slots"] = None
    report = evaluate(plan)
    assert report["status"] == "HOLD"
    assert report["headroom_after_allowances"] is None
    assert "missing effective pool limit" in report["reasons"][0]


@pytest.mark.parametrize("key", ALLOWANCES)
def test_each_allowance_is_mandatory_and_limits_combined_budget(plan, key):
    plan["allowances"][key] += 1
    report = evaluate(plan)
    assert report["status"] == "HOLD"
    assert report["headroom_after_allowances"] == -1
    assert report["scenario_shortfall"] == 1
    plan["allowances"][key] = None
    report = evaluate(plan)
    assert report["status"] == "HOLD"
    assert report["headroom_after_allowances"] is None
    del plan["allowances"][key]
    with pytest.raises(InvalidBudget):
        evaluate(plan)


@pytest.mark.parametrize("key", ["checkout", "operations"])
def test_empty_critical_headroom_cannot_pass(plan, key):
    plan["allowances"][key] = 0
    assert evaluate(plan)["status"] == "HOLD"


@pytest.mark.parametrize("bad", [True, False, "9", 0, -1, 1.1, 2**31, None])
def test_invalid_process_counts_refuse(plan, bad):
    plan["services"]["worker"]["revisions"][0]["processes"] = bad
    with pytest.raises(InvalidBudget):
        evaluate(plan)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda services: services.pop("worker"),
        lambda services: services.update(unexpected={}),
        lambda services: services["gateway"]["revisions"].clear(),
        lambda services: services["web"]["revisions"].append(services["web"]["revisions"][0]),
        lambda services: services["web"]["revisions"][0]["pools"]["sync"].update(placement="separate"),
        lambda services: services["worker"]["revisions"][0]["pools"]["sync"].update(slots=1),
        lambda services: services["web"]["revisions"][0]["pools"]["main"].update(placement="separate"),
        lambda services: services["gateway"]["revisions"][0]["pools"].pop("pci_kb"),
        lambda services: services["gateway"]["revisions"][0]["pools"]["pci_kb"].update(placement="remote"),
        lambda services: services["gateway"]["revisions"][0]["pools"]["ingredient_signal"].update(slots=0),
    ],
)
def test_malformed_inventory_refuses(plan, mutation):
    mutation(plan["services"])
    with pytest.raises(InvalidBudget):
        evaluate(plan)


def test_cli_exit_codes_and_no_reflection(plan, tmp_path):
    path = tmp_path / "inventory.json"

    def run(text, expected):
        path.write_text(text)
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(ROOT / "scripts/ops/discovery_fleet_budget.py"), str(path)],
            text=True,
            capture_output=True,
            timeout=20,
        )
        assert result.returncode == expected
        assert not result.stderr and "sensitive" not in result.stdout
        return json.loads(result.stdout)["status"]

    assert run(json.dumps(plan), 0) == "FIT"
    plan["max_connections"] = 1
    assert run(json.dumps(plan), 1) == "HOLD"
    assert run('{"sensitive": 1, "sensitive": 2}', 2) == "INVALID"
    assert run('{"sensitive": 1}', 2) == "INVALID"
    assert run("sensitive", 2) == "INVALID"
