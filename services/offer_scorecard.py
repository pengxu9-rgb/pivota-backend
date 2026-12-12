"""Staff-only, bounded acquisition cohorts. Never expose a buyer or an order ID."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from db.database import database
from services.agent_activity_report import Window, _aware, test_purchase_ids

# One snapshot. Observations only join shopping rows, payments only agent rows.
# Canonical bindings are single-item checkouts. The most recent verified cumulative
# refund total is applied once. No join to a current product or user directory.
_SQL = """
SELECT i.owner_hash, i.request_id, i.entry_mode, i.identity_basis, i.created_at AS acquired,
       o.event, o.action_id AS observed_action, o.created_at AS observed_at,
       b.rail,b.rail_purchase_id,b.action_id,b.created_at AS started,b.currency,b.market,
       b.merchant_domain,b.product_key,b.variant_id,b.quantity,b.unit_minor,
       f.submission_key,f.fact,f.amount_minor,f.currency AS paid_currency,f.receipt_key,f.occurred_at,
       (SELECT MAX(r.refunded_minor) FROM offer_payment_adjustments r
        WHERE r.rail=b.rail AND r.rail_purchase_id=b.rail_purchase_id AND r.receipt_key=f.receipt_key) AS refunded,
       g.valid_from, g.valid_until,
       (SELECT p.id FROM agent_purchases p
        WHERE p.rail=b.rail AND p.rail_purchase_id=b.rail_purchase_id AND p.agent_id=b.agent_id
          AND p.agent_user_ref_hash=b.owner_hash) AS parent_id
FROM offer_intents i
LEFT JOIN offer_observations o USING(channel,agent_id,owner_hash,request_id)
LEFT JOIN offer_checkout_bindings b USING(channel,agent_id,owner_hash,request_id)
LEFT JOIN offer_payment_facts f ON f.rail=b.rail AND f.rail_purchase_id=b.rail_purchase_id
LEFT JOIN offer_graph_grants g ON g.agent_id=b.agent_id AND g.merchant_domain=b.merchant_domain
WHERE i.channel=:channel AND i.agent_id=:agent AND i.is_test=:test
  AND i.created_at>=:since AND i.created_at<:until
LIMIT 20001
"""


def _ratio(n, d):
    return {"numerator": n, "denominator": d, "rate": round(n / d, 6) if d else None}


def _submission(facts):
    paid = facts.get("paid")
    negative = "failed" in facts or "declined" in facts
    if "conflict" in facts or (negative and paid):
        return "conflict"
    if paid:
        amount = paid["amount_minor"]
        if not (paid["receipt_key"] and amount and amount > 0
                and paid["paid_currency"] == paid["currency"]):
            return "conflict"
        return "paid"
    return "failed" if negative else "unresolved"


def _matches(facts):
    paid, line = facts["paid"], facts.get("receipt_matched")
    return bool(line and paid["receipt_key"] == line["receipt_key"]
                and paid["amount_minor"] == line["amount_minor"]
                and paid["paid_currency"] == line["paid_currency"])


def _summarize(rows, *, channel, now, hours):
    requests, choices, checkouts, submissions = {}, set(), {}, defaultdict(lambda: defaultdict(dict))
    excluded = test_purchase_ids()
    omit = {(r["owner_hash"], r["request_id"]) for r in rows
            if r["rail_purchase_id"] in excluded or r["parent_id"] in excluded}
    observations = Counter()
    for r in rows:
        key = (r["owner_hash"], r["request_id"])
        start = _aware(r["acquired"])
        if key in omit or start > now:
            continue
        requests[key] = r
        end = min(now, start + timedelta(hours=hours))
        if r["event"] and _aware(r["observed_at"]) <= end:
            observations[r["event"]] += 1
        if not r["rail"] or _aware(r["started"]) > end:
            continue
        checkout = (r["rail"], r["rail_purchase_id"])
        # Keys are advisory. A different resolved seller or variant cannot be
        # collapsed just by claiming the same action ID.
        choice = (key, r["action_id"], r["merchant_domain"], r["product_key"], r["variant_id"],
                  r["quantity"], r["unit_minor"], r["currency"])
        choices.add(choice)
        checkouts[checkout] = (key, choice, r)
        if r["fact"] and (r["fact"] == "adjustment_conflict" or _aware(r["occurred_at"]) <= end):
            submissions[checkout][r["submission_key"]][r["fact"]] = r

    if channel == "shopping":
        return {"requests": len(requests), "events": dict(observations),
                "requests_with_account": sum(r["identity_basis"] == "account" for r in requests.values()),
                "authority": "observation_only"}

    totals, by_rail = Counter(), defaultdict(Counter)
    by_merchant = defaultdict(Counter)
    times = defaultdict(list)
    converted, converted_choices, graph = set(), set(), defaultdict(Counter)
    for checkout, (key, choice, row) in checkouts.items():
        rail = by_rail[checkout[0]]
        rail["checkouts"] += 1
        actions = list(submissions[checkout].values())
        attempts = sorted((a for a in actions if "dispatched" in a),
                          key=lambda a: (_aware(a["dispatched"]["occurred_at"]), a["dispatched"]["submission_key"]))
        orphan = any(("rail_completed" in a or "paid" in a or "receipt_matched" in a or "conflict" in a)
                     and "dispatched" not in a for a in actions)
        totals["orphan_evidence"] += orphan
        results = [_submission(a) for a in attempts]
        pays = [a for a, status in zip(attempts, results) if status == "paid"]
        held = orphan or any(s in {"conflict", "unresolved"} for s in results)
        matched = len(pays) == 1 and not held and _matches(pays[0])
        adjustment_conflict = any("adjustment_conflict" in a for a in actions)
        totals["reconciliation_required"] += int(
            adjustment_conflict or held or (bool(pays) and not matched)
            or (any("held" in a for a in actions) and not attempts)
        )
        for payment in pays:
            elapsed = _aware(payment["paid"]["occurred_at"]) - _aware(payment["dispatched"]["occurred_at"])
            if elapsed >= timedelta():
                times[checkout[0]].append(int(elapsed.total_seconds() * 1000))
        bucket = by_merchant[(row["merchant_domain"], row["market"], checkout[0])]
        bucket.update(checkouts=1, matched=int(matched), submitted=len(attempts), paid=len(pays))
        totals["paid_checkouts"] += bool(pays)
        totals["unconfirmed"] += bool(pays) and not matched
        totals["converted_checkouts"] += matched
        totals["first_ok"] += bool(results) and results[0] == "paid"
        totals["attempted_checkouts"] += bool(attempts)
        totals["unresolved"] += sum(s in {"conflict", "unresolved"} for s in results)
        for bucket in (totals, rail):
            bucket["submitted"] += len(attempts)
            bucket["paid"] += len(pays)
        if matched:
            converted.add(key)
            converted_choices.add(choice)
            paid = pays[0]["paid"]
            refund = paid["refunded"] or 0
            # Commercial rights must cover the event and remain active today.
            if (not adjustment_conflict and row["valid_from"] and _aware(row["valid_from"]) <= _aware(row["started"])
                    and now < _aware(row["valid_until"]) and 0 <= refund <= paid["amount_minor"]):
                dims = (row["merchant_domain"], row["product_key"], row["variant_id"], row["market"], row["currency"])
                graph[dims].update(orders=1, units=row["quantity"], gross_minor=paid["amount_minor"],
                                   refunded_minor=refund, net_minor=paid["amount_minor"]-refund)

    return {
        "requests": len(requests), "accepted_choices": len(choices), "checkouts": len(checkouts),
        "request_conversion": _ratio(len(converted), len(requests)),
        "buyer_conversion": _ratio(len({k[0] for k in converted}), len({k[0] for k in requests})),
        "accepted_choice_conversion": _ratio(len(converted_choices), len(choices)),
        "checkout_conversion": _ratio(totals["converted_checkouts"], len(checkouts)),
        "submission_success": _ratio(totals["paid"], totals["submitted"]),
        "first_submission_success": _ratio(totals["first_ok"], totals["attempted_checkouts"]),
        "unresolved_submissions": _ratio(totals["unresolved"], totals["submitted"]),
        "paid_without_confirmation": _ratio(totals["unconfirmed"], totals["paid_checkouts"]),
        "reconciliation_required": totals["reconciliation_required"],
        "evidence_without_dispatch": totals["orphan_evidence"],
        "rail_summary": {name: {"checkouts": c["checkouts"], "submission_success": _ratio(c["paid"], c["submitted"])}
                         for name, c in sorted(by_rail.items())},
        "merchant_summary": [
            {"store": k[0], "market": k[1], "rail": k[2],
             "checkout_conversion": _ratio(c["matched"], c["checkouts"]),
             "submission_success": _ratio(c["paid"], c["submitted"])}
            for k, c in sorted(by_merchant.items()) if c["checkouts"] >= 5
        ],
        "dispatch_to_verified_payment_ms": {
            name: {"count": len(values), "p50": sorted(values)[(len(values)-1)//2],
                   "p95": sorted(values)[(95*len(values)-1)//100]}
            for name, values in times.items() if len(values) >= 5
        },
        "graph": [{"store": k[0], "product": k[1], "variant": k[2], "market": k[3], "currency": k[4], **counts}
                  for k, counts in sorted(graph.items()) if counts["orders"] >= 5],
    }


async def report(*, channel: str, agent_id: str, window: Window, hours: int = 168, test: bool = False):
    if hours not in (24, 168) or channel not in ("agent", "shopping"):
        raise ValueError("Invalid cohort")
    now = datetime.now(timezone.utc)
    rows = await database.fetch_all(_SQL, {"channel": channel, "agent": agent_id, "test": test,
                                           "since": window.since, "until": window.until})
    if len(rows) > 20000:
        raise ValueError("Cohort exceeds row limit. Shorten the window.")
    groups = defaultdict(list)
    for row in rows:
        groups[row["entry_mode"]].append(row)
    summaries = {mode: _summarize(group, channel=channel, now=now, hours=hours)
                 for mode, group in sorted(groups.items())}
    if test:
        for summary in summaries.values():
            summary.pop("graph", None)
    return {"version": 2, "is_test": test, "channel": channel, "from": window.start.isoformat(), "to": window.end.isoformat(),
            "as_of": now.isoformat(), "hours": hours, "preliminary": window.until + timedelta(hours=hours) > now,
            "by_entry": summaries}
