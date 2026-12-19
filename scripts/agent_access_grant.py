"""Compile one short-lived grant from private stdin. No database, network or credential access."""
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.agent_rollout import MAX_AGE, fingerprint  # noqa: E402

KINDS = {
    "pilot": ("MCP_PILOT_BUYERS_JSON", "buyer-v1"),
    "review": ("MCP_REVIEWERS_JSON", "review-v1"),
    "vic": ("AGENPAZ_VIC_EVIDENCE_JSON", "vic-v1"),
}


def compile_grant(data, now):
    kind, identity, expires, allowed, *owner = data
    setting, tag = KINDS[kind]
    ttl = MAX_AGE[setting]
    if not isinstance(identity, list) or len(identity) != (3 if kind == "vic" else 4):
        raise ValueError
    if (type(expires) is not int or not now < expires <= now + ttl or type(allowed) is not bool
            or not all(isinstance(s, str) and 0 < len(s) <= 512 and s == s.strip() for s in identity)
            or not re.fullmatch("[A-Za-z0-9_-]{1,128}", identity[0])):
        raise ValueError
    if kind != "vic" and (not identity[1].startswith("https://") or identity[3].startswith("mcpguest_")
                          or not re.fullmatch("[A-Za-z0-9_-]{1,128}", identity[2])):
        raise ValueError
    row = [fingerprint(tag, *identity), now, expires, allowed]
    if owner:
        if (kind != "pilot" or identity[2] != "direct" or len(owner) != 1
                or not re.fullmatch("[0-9a-f]{64}", owner[0])):
            raise ValueError
        row.append(fingerprint("owner-v1", identity[0], owner[0]))
    return {setting: [row]}


if __name__ == "__main__":
    try:
        print(json.dumps(compile_grant(json.loads(sys.stdin.buffer.read(8193)), int(time.time()))))
    except (TypeError, ValueError, KeyError, RecursionError):
        sys.exit("Invalid identity, decision or expiry. No grant produced.")
