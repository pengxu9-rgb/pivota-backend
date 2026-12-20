#!/usr/bin/env python3
"""Offline PostgreSQL connection sizing. See docs/discovery-fleet-budget.md."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

POOLS = {
    "web": ("main", "sync"),
    "worker": ("main", "sync"),
    "gateway": ("main", "pci_kb", "ingredient_reference", "ingredient_signal"),
}
ALLOWANCES = ("server_reserved", "operations", "checkout", "jobs", "direct", "rollout_extra", "other")


class InvalidBudget(ValueError):
    """Report schema locations only. Never echo input values or unknown fields."""


def _object(value, fields, path):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise InvalidBudget(f"{path}: expected exactly {', '.join(fields)}")
    return value


def _integer(value, path, minimum=1):
    # JSON booleans compare like integers in Python.
    if type(value) is not int or not minimum <= value <= 2**31 - 1:
        raise InvalidBudget(f"{path}: expected an integer from {minimum} to 2147483647")
    return value


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InvalidBudget("duplicate JSON key")
    return result


def _maximum(service_limit, revisions):
    """Fill a shared instance cap from the most expensive revision first."""
    demand = 0
    for slots, limit in sorted(revisions, reverse=True):
        count = min(service_limit, limit)
        demand += slots * count
        service_limit -= count
    return demand


def _service(name, service, holds):
    _object(service, ("service_limit", "revisions"), name)
    cap = _integer(service["service_limit"], f"{name}.service_limit")
    revisions = service["revisions"]
    if not isinstance(revisions, list) or not revisions:
        raise InvalidBudget(f"{name}.revisions: expected at least one revision")
    seen = set()
    main = []
    combined = []
    for index, row in enumerate(revisions):
        path = f"{name}.revisions[{index}]"
        _object(row, ("id", "instance_limit", "processes", "pools"), path)
        revision = row["id"]
        if not isinstance(revision, str) or not revision.strip() or revision != revision.strip() or revision in seen:
            raise InvalidBudget(f"{path}.id: expected a unique nonempty revision")
        seen.add(revision)
        limit = _integer(row["instance_limit"], f"{path}.instance_limit")
        processes = _integer(row["processes"], f"{path}.processes")
        pools = _object(row["pools"], POOLS[name], f"{path}.pools")
        per_process = 0
        for kind in POOLS[name]:
            key = f"{path}.pools.{kind}"
            pool = _object(pools[kind], ("placement", "slots"), key)
            target = pool["placement"]
            if target not in ("primary", "separate", "unknown", "disabled"):
                raise InvalidBudget(f"{key}.placement: invalid placement")
            if kind == "main" and target not in ("primary", "unknown"):
                raise InvalidBudget(f"{key}: main pool must be counted on the primary")
            if kind == "sync" and target not in ("disabled", pools["main"]["placement"]):
                raise InvalidBudget(f"{key}: sync engine shares the backend main binding")
            if target == "disabled":
                if _integer(pool["slots"], f"{key}.slots", 0) != 0:
                    raise InvalidBudget(f"{key}: disabled pool requires zero slots")
                continue
            if target == "unknown":
                holds.append(f"{key}: verify physical database placement")
            if pool["slots"] is None:
                holds.append(f"{key}: missing effective pool limit")
                continue
            slots = _integer(pool["slots"], f"{key}.slots")
            if target != "separate":
                per_process += slots
            if kind == "main":
                main.append((slots * processes, limit))
        combined.append((per_process * processes, limit))

    # Peak main and peak combined can occur on different revisions. Never sum
    # separate per-pool maxima across revisions sharing a service cap.
    return {"main": _maximum(cap, main), "combined": _maximum(cap, combined)}


def evaluate(plan):
    """Return a conditional sizing result. FIT cannot authorize deployment."""
    _object(plan, ("version", "max_connections", "allowances", "services"), "plan")
    if _integer(plan["version"], "version") != 1:
        raise InvalidBudget("unsupported version")
    capacity = _integer(plan["max_connections"], "max_connections")
    services = _object(plan["services"], POOLS, "services")
    holds = []
    totals = {name: _service(name, services[name], holds) for name in POOLS}
    pooled = sum(v["combined"] for v in totals.values())
    allowances = _object(plan["allowances"], ALLOWANCES, "allowances")
    extra = 0
    for key in ALLOWANCES:
        if allowances[key] is None:
            holds.append(f"allowances.{key}: missing bound")
        else:
            extra += _integer(allowances[key], f"allowances.{key}", 0)
            if key in ("checkout", "operations") and allowances[key] == 0:
                holds.append(f"allowances.{key}: no headroom provided")

    remaining = capacity - pooled - extra
    complete = not holds
    if remaining < 0:
        holds.append("counted pools and allowances exceed max_connections")
    return {
        "status": "HOLD" if holds else "FIT",
        "reasons": holds,
        "max_connections": capacity,
        "counted_pools_by_service": totals,
        "counted_main": sum(v["main"] for v in totals.values()),
        "counted_pools": pooled,
        "counted_allowances": extra,
        "scenario_shortfall": max(0, -remaining),
        "headroom_after_allowances": remaining if complete else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    args = parser.parse_args()
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        report = evaluate(plan)
    except InvalidBudget as exc:
        report = {"status": "INVALID", "reasons": [str(exc)]}
    except (OSError, ValueError, RecursionError):
        report = {"status": "INVALID", "reasons": ["unreadable or malformed JSON plan"]}
    print(json.dumps(report, indent=2))
    return {"FIT": 0, "HOLD": 1, "INVALID": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
