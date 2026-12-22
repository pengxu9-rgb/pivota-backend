"""The production PDP smoke opens only portal pages that exist (scripts/smoke_pdp_governance_production.py)."""

from urllib.parse import urlparse

from scripts.smoke_pdp_governance_production import _portal_pages


def test_the_smoke_opens_the_kept_pages_and_none_of_the_retired_ones():
    pages = _portal_pages("https://employee.example.test", "https://merchant.example.test", "pdp/1")
    employee = [urlparse(p).path for p in pages if urlparse(p).netloc == "employee.example.test"]
    # pivota-employee-portal#115 removed Finance, MCP monitors, Orders sidecar, PSP Overview and review Import.
    assert employee == [
        "/dashboard/pdps",
        "/dashboard/pdps/detail",
        "/dashboard/platform-reports",
        "/dashboard/merchants",
    ]
    assert "https://employee.example.test/dashboard/pdps/detail?pdpId=pdp%2F1" in pages
    assert "https://merchant.example.test/dashboard/pdp-status" in pages
