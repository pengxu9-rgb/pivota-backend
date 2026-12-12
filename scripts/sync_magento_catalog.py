"""Resume a merchant/view sync against Pivota. Store no credentials in the checkpoint."""
import argparse
import fcntl
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx


def sync(args, client):
    base = args.base_url.rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}):
        raise ValueError("Pivota origin must be HTTPS or loopback HTTP")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Invalid Pivota origin")
    state_file = Path(args.checkpoint)
    scope = {"origin": base, "store": args.store_id, "view": args.store_view_code}
    def save(state):
        temporary = state_file.with_suffix(state_file.suffix + ".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        os.replace(temporary, state_file)

    with state_file.with_suffix(state_file.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(state_file.read_text()) if state_file.exists() else {"scope": scope}
        if state.get("scope") != scope:
            raise ValueError("Checkpoint belongs to another source")
        if "run_start" not in state:
            state.update(run_start=datetime.now(timezone.utc).isoformat(), after=0,
                         since=None if args.full else state.get("last_completed_start"))
            save(state)
        elif args.full and state.get("since"):
            raise ValueError("An incremental pass is pending; resume it before starting a full pass")
        while True:
            body = {"store_view_code": args.store_view_code, "updated_since": state["since"],
                    "after_entity_id": state["after"], "limit": args.page_size}
            r = client.post(f"{base}/integrations/magento/{quote(args.store_id, safe='')}/catalog/sync-page", json=body)
            r.raise_for_status()
            result = r.json()
            after = result["next_after_entity_id"]
            if result["store_id"] != args.store_id or result["store_view_code"] != args.store_view_code:
                raise ValueError("Source response scope mismatch")
            if after is None:
                save({"scope": scope, "last_completed_start": state["run_start"]})
                break
            if type(after) is not int or after <= state["after"]:
                raise ValueError("Magento cursor did not advance")
            state["after"] = after
            save(state)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base-url", required=True)
    p.add_argument("--store-id", required=True)
    p.add_argument("--store-view-code", required=True)
    p.add_argument("--checkpoint", required=True)
    p.add_argument("--page-size", type=int, default=50)
    p.add_argument("--full", action="store_true")
    with httpx.Client(headers={"Authorization": "Bearer " + os.environ["PIVOTA_MERCHANT_TOKEN"]},
                      follow_redirects=False, trust_env=False, timeout=300) as client:
        sync(p.parse_args(), client)
