"""The backend's real wire answers for the gateway's MARKET_NOT_SUPPORTED contract test (PIVOTA-Agent
tests/fixtures/market-not-supported-backend-wire), written by the route tests that produce them.

Set `MARKET_NOT_SUPPORTED_WIRE_OUT` to a directory to record them; unset (always, in CI), nothing is written.
The starter caps' refusal (PIVOTA-Agent tests/fixtures/agent-daily-limit-backend-wire) is recorded the same way, under
`AGENT_DAILY_LIMIT_WIRE_OUT`.
"""

import json
import os
from pathlib import Path

WIRE_OUT_ENV = "MARKET_NOT_SUPPORTED_WIRE_OUT"
DAILY_LIMIT_WIRE_OUT_ENV = "AGENT_DAILY_LIMIT_WIRE_OUT"


def record_wire(name, response, *, env=WIRE_OUT_ENV):
    """Write `{status, body}` of an httpx response as `<name>.json` under the directory the setting names."""
    out = os.environ.get(env)
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        record = {"status": response.status_code, "body": response.json()}
        (Path(out) / f"{name}.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
