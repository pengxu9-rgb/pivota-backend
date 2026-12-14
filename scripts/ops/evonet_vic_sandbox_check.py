"""Run as python -m scripts.ops.evonet_vic_sandbox_check, optionally with --check-member.

No member data or provider response is printed. Configuration check by
default. Explicit probe performs one filtered GET and no writes.
"""
import argparse
import asyncio


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-member", action="store_true", help="Check token-service list permission once")
    args = parser.parse_args()
    from services.payment_orchestration import evonet_vic_sandbox as sandbox

    if not sandbox.configured():
        print("Unavailable. Check local sandbox settings, approved test origin, member and dedicated key.")
        return 2
    if not args.check_member:
        print("Local configuration accepted. No request sent.")
        return 0
    if not asyncio.run(sandbox.check_member()):
        print("Member list access unverified.")
        return 1
    print("Member list accessible. Reusable authorization and card mapping remain unverified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
