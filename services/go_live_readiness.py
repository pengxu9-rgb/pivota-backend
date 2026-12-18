"""Read sandbox readiness through the portal signer without granting worker provisioning rights."""
import asyncio
import os
import re

import httpx

from config.platform import is_sandbox
from services import sandbox_provision_client as sandbox

PATH = "/internal/go-live/sandbox-readiness"
AUDIENCE = "https://api.pivota.cc" + PATH
WORKER = "sa-worker@pivota-prod.iam.gserviceaccount.com"


def production_service(name: str) -> bool:
    return (not is_sandbox() and os.getenv("K_SERVICE") == name and os.getenv("GOOGLE_CLOUD_PROJECT") == "pivota-prod"
            and os.getenv("PIVOTA_ENV") == "production")


def _token() -> str:
    from google.auth.transport.requests import Request
    from google.oauth2.id_token import fetch_id_token

    return fetch_id_token(Request(), AUDIENCE)


async def portal_readiness(agent_id: str, sandbox_id: str) -> sandbox.Readiness:
    """Only a matching active link and two explicit booleans are evidence."""
    try:
        if not production_service("worker") or not re.fullmatch(r"agent_[A-Za-z0-9_-]{1,64}", agent_id):
            raise ValueError
        token = await asyncio.wait_for(asyncio.to_thread(_token), 3)
        async with httpx.AsyncClient(timeout=9, follow_redirects=False, trust_env=False) as client:
            response = await client.post(AUDIENCE + "/" + agent_id,
                                         headers={"Authorization": "Bearer " + token})
        if response.status_code != 200:
            raise ValueError
        data = response.json()
        if (data["sandbox_agent_id"] != sandbox_id or type(data["issuer_registered"]) is not bool
                or type(data["test_purchase_completed"]) is not bool):
            raise ValueError
        return sandbox.Readiness(data["issuer_registered"], data["test_purchase_completed"])
    except Exception:
        raise sandbox.SandboxProvisionError(sandbox.SANDBOX_UNAVAILABLE) from None
