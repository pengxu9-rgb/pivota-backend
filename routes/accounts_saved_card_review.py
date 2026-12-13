"""Shopping Agent's first-party review endpoint. Deliberately NOT mounted.

Only an isolated test app installs this router. No agent key, checkout
link, MCP action, browser query, or conversational confirmation path.
"""
import json
import os

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from services.payment_orchestration import saved_card_evidence as evidence

router = APIRouter(include_in_schema=False)
_ORIGIN = "https://agent.pivota.cc"
_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def _unique(pairs: list) -> dict:
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


async def _command(request: Request) -> tuple[str, str]:
    raw = bytearray()
    async for part in request.stream():
        if len(raw) + len(part) > 256:
            raise ValueError
        raw.extend(part)
    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if type(body) is not dict:
        raise ValueError
    action = body.get("action")
    key = "handle" if action == "prepare" else "review_id"
    if set(body) != {"action", key} or type(body[key]) is not str or type(action) is not str:
        raise ValueError
    return action, body[key]


@router.post("/accounts/purchases/{purchase_id}/saved-card-review")
async def saved_card_review(purchase_id: str, request: Request) -> JSONResponse:
    def error(status: int, code: str) -> JSONResponse:
        return JSONResponse({"error": code}, status_code=status, headers=_HEADERS)

    if os.getenv(evidence.ENABLED) != "1":
        return error(404, "not_available")
    # Strict browser origin + custom header (requires a CORS preflight).
    # Reject ambiguous or duplicate headers, including cookie shadowing.
    if (request.url.query or request.headers.getlist("origin") != [_ORIGIN]
            or request.headers.getlist("x-pivota-review") != ["1"]
            or request.headers.getlist("content-type") != ["application/json"]
            or "authorization" in request.headers):
        return error(403, "review_forbidden")
    cookies = request.headers.getlist("cookie")
    if len(cookies) != 1 or sum(part.strip().partition("=")[0].strip() == "acc_access_token"
                                for part in cookies[0].split(";")) != 1:
        return error(401, "account_required")
    try:
        action, reference = await _command(request)
    except (ValueError, RecursionError):
        return error(400, "invalid_review")
    try:
        view = await evidence.review(purchase_id=purchase_id, cookie=request.cookies.get("acc_access_token", ""),
                                     action=action, reference=reference)
    except evidence.Refused as refusal:
        return error(refusal.status, refusal.code)
    except Exception:
        # A failed read or ambiguous commit is never permission to retry payment.
        # The session can recover with the same prepare/decision or a status read.
        return error(503, "review_unavailable")
    return JSONResponse(view, headers=_HEADERS)
