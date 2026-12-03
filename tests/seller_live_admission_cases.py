"""Evidence cases shared by tests/test_seller_live_admission.py (the Python check, services/seller_admission/agent_admission
.evidence_ok) and tests/test_seller_live_admission_postgres.py (migration 304's seller_admission_agent_evidence_ok), so
the writer's own check and the database's CHECK are held to the same answers. Invented names only. Not a test module.
"""

from __future__ import annotations

from typing import Any, Dict, List


def item(**over: Any) -> Dict[str, Any]:
    base = {"check": "brand_listed", "source": "ucp_door.search_catalog", "read_at": "2026-11-29T08:30:15Z",
            "result": "pass"}
    base.update(over)
    return base


#: Shared with the Postgres file, which runs each through seller_admission_agent_evidence_ok.
EVIDENCE_CASES = [
    ("one_item", [item()], True),
    ("empty", [], True),
    ("a_date_only_read_at", [item(read_at="2026-11-29")], True),
    ("micro_seconds", [item(read_at="2026-11-29T08:30:15.123456Z")], True),
    ("a_policy_link", [item(source="https://examplestore.test/policies/refund-policy")], True),
    ("an_http_link", [item(source="http://examplestore.test/")], True),
    ("sixteen_items", [item()] * 16, True),
    ("seventeen_items", [item()] * 17, False),
    ("an_extra_key", [{**item(), "body": "x"}], False),
    ("a_missing_key", [{k: v for k, v in item().items() if k != "result"}], False),
    ("a_number_result", [item(result=1)], False),
    ("an_unknown_result", [item(result="maybe")], False),
    ("a_capital_check", [item(check="Brand")], False),
    ("a_link_with_a_query", [item(source="https://examplestore.test/p?email=x")], False),
    ("a_link_with_a_fragment", [item(source="https://examplestore.test/p#x")], False),
    ("a_link_with_user_info", [item(source="https://user@examplestore.test/")], False),
    ("a_link_with_a_port", [item(source="https://examplestore.test:8443/")], False),
    ("an_upper_case_host", [item(source="https://ExampleStore.test/")], False),
    ("a_space_in_the_source", [item(source="ucp door")], False),
    ("a_long_link", [item(source="https://examplestore.test/" + "a" * 500)], False),
    ("a_percent_encoded_email", [item(source="https://examplestore.test/p/jane%40example.test")], False),
    ("a_percent_encoded_query", [item(source="https://examplestore.test/p%3Femail%3Dx")], False),
    ("a_question_mark", [item(source="https://examplestore.test/p?")], False),
    ("a_local_read_at", [item(read_at="2026-11-29T08:30:15+08:00")], False),
    ("a_non_object", ["pass"], False),
]


def sized_evidence(size: int) -> List[Dict[str, Any]]:
    """Agent evidence of exactly `size` bytes as Postgres prints it (sizes from about 900 up to well past the cap)."""
    from services.seller_admission.agent_admission import evidence_size

    base = [item(source="https://examplestore.test/" + "a" * 300)] * 2
    last = item(source="https://examplestore.test/")
    grow = size - evidence_size(base + [last])
    filler = []
    while grow > 0:
        step = min(grow, 400)
        candidate = item(source="https://examplestore.test/" + "c" * max(step - 30, 0))
        added = evidence_size(base + filler + [candidate, last]) - evidence_size(base + filler + [last])
        if added > grow:
            break
        filler.append(candidate)
        grow -= added
    out = base + filler + [item(source="https://examplestore.test/" + "b" * grow)]
    assert evidence_size(out) == size, (evidence_size(out), size)
    return out
