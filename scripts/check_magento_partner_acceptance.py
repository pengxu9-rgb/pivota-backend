"""Compare three redacted records from a supervised partner acceptance run, offline.

Usage: python scripts/check_magento_partner_acceptance.py < evidence.json
Writes a proposed acceptance_signal payload. A reviewer verifies provenance and
deposits the result with the existing audit evidence writer. No network or DB access.
"""
import json
import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class OrderTerms(Record):
    store_id: str = Field(min_length=1, max_length=128)
    store_view_code: str = Field(pattern=r"^[a-zA-Z0-9_]{1,64}$")
    market: str = Field(pattern=r"^[A-Z]{2}$")
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    variant_sku: str = Field(min_length=1, max_length=64)
    quantity: int = Field(gt=0)
    total_minor: int = Field(gt=0)


class Approval(Record):
    terms: OrderTerms
    buyer_approved: bool
    merchant_authorized: bool


class PartnerResult(Record):
    terms: OrderTerms
    rail: Literal["a2a", "reap"]
    program: Literal["vic", "mastercard_agent_pay"]
    program_confirmed: bool
    checkout_completed: bool
    # An operator hashes the merchant's order reference in both source records.
    order_reference_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class MerchantResult(Record):
    terms: OrderTerms
    order_reference_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    method: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    merchant_is_payee: bool
    partner_handled_payment: bool
    charge_confirmed: bool


class AcceptanceRun(Record):
    verification_mode: Literal["fixture", "partner_sandbox", "supervised_live"]
    approval: Approval
    partner: PartnerResult
    merchant: MerchantResult

    def receipt(self) -> dict:
        approval, partner, merchant = self.approval, self.partner, self.merchant
        terms = approval.terms
        same_order = partner.terms == merchant.terms == terms
        checks = {
            "merchant_authorized": approval.merchant_authorized,
            "partner_program_confirmed": partner.program_confirmed,
            "exact_variant": same_order,
            "approved_total_matches_charge": approval.buyer_approved and same_order and merchant.charge_confirmed,
            "merchant_order_reconciled": partner.checkout_completed and same_order
                and partner.order_reference_digest == merchant.order_reference_digest,
            "merchant_is_payee": merchant.merchant_is_payee,
            "partner_handled_payment": merchant.partner_handled_payment,
        }
        return {
            **terms.model_dump(include={"store_id", "store_view_code", "market", "currency"}),
            "rail": partner.rail, "program": partner.program, "method": merchant.method,
            "environment": {"fixture": "fixture", "partner_sandbox": "sandbox",
                            "supervised_live": "production"}[self.verification_mode],
            "verification_mode": self.verification_mode,
            "outcome": "passed" if all(checks.values()) else "failed", **checks,
        }


def main() -> int:
    try:
        data = sys.stdin.buffer.read(65537)
        if len(data) > 65536:
            raise ValueError
        receipt = AcceptanceRun.model_validate_json(data).receipt()
    except (ValueError, ValidationError):
        print("Invalid evidence shape. Supply only the redacted acceptance fields.", file=sys.stderr)
        return 2
    print(json.dumps(receipt, sort_keys=True))
    return 0 if receipt["outcome"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
