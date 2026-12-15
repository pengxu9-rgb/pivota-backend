"""Purchases are opened through the gateway: the purchase-opening POSTs require the GATEWAY's signed identity.

WHY. Partners buy only through MCP, via the PIVOTA-Agent gateway. The purchase routes authenticate the AGENT (its
API key, or a checkout token) and the buyer, and the gateway forwards the partner agent's own key, so an agent key
alone cannot tell a purchase that came through the gateway from one posted straight at this backend. The gateway
also sends its own Google-signed Cloud Run identity token (`GATEWAY_IDENTITY_HEADER`); this module checks it with the
PURCHASE channel's verifier (utils/gateway_oidc_auth.py `verify_purchase_gateway_identity`: its own audience and
service-account allow-list, never the ops route's).

WHERE. `require_gateway_channel` is a FastAPI dependency, put on a route with `dependencies=[Depends(...)]`. It
depends on the route's agent-context dependency itself, so it runs AFTER the agent is authenticated (a caller with no
key still gets that dependency's 401, never this 403). On: POST /agent/v2/commerce/purchases and its link preview
.../purchases/prepare, POST /agent/v2/commerce/reap/purchases, .../purchases/prepare and .../purchases/{id}/resume.
NOT on .../reap/purchases/recover (a read-only
lookup of the caller's own attempt) and not on any GET. tests/test_purchase_gateway_channel.py fails
when a POST on either router carries neither the dependency nor an allowlist entry.

THE DIAL. `AGENT_PURCHASE_GATEWAY_ONLY` = off | shadow | enforce, read per call; unset = off; any other value = off,
with a rate-limited warning naming it.
  * off: nothing is read, nothing is logged; the routes behave exactly as before.
  * shadow: the identity is verified and one WARNING line per call says what enforce would do. Never refuses.
  * enforce: a request without a verified identity is refused 403 `{"detail": {"error": "gateway_required", ...}}`,
    an HTTPException raised here, NEVER a `PurchaseRefused` (whose default status is 409, and whose refusals a key
    can remember). An UNCONFIGURED purchase verifier refuses too (fail closed), logged as verdict `unconfigured`.

THE SAME-KEY REPLAY (the two creates only). Both creates answer a same-key, same-body retry of a purchase the
caller's key already opened BEFORE any dial. A direct caller whose purchase is in flight when enforce is switched on
must still be able to read it back by retrying, or it is stranded and may buy again under a new key. So on the two
creates the dependency DEFERS its refusal (`defer_for_replay=True`): it marks the request, and the handler calls
`settle_deferred` right after its replay lookup -- a replay (and the conflict naming the caller's own purchase)
is answered exactly as before, INCLUDING its writes: a Reap replay with create on records the buyer's consent again
(`_record_consent`), as every Reap replay does; it opens nothing. Everything else, including any refusal raised
before the lookup, is the 403. Nothing a deferred request does before the lookup writes anything: it is the same
read `/recover` makes. AND FAIL CLOSED AT THE OPEN POINTS: a request that was deferred stays marked unverified for
its whole life, and every place these routes open a purchase (`refuse_at_open_point`: the A2A create before its
click, in `_commit_a2a_selection`, which both the indexed and the live connected-Shopify selection reach; the Reap
create before it mints a buyer) refuses it again, so a future early return or a new path that skips
the settle still cannot open a purchase without the gateway.

COST. With Google's certs warm the verification runs on the event loop in the cache-only mode
(`gateway_oidc_auth.certs_cache_only`), which cannot reach the network: a few milliseconds of CPU, no wait. A token
whose key the warm document does not know yet (Google published a new key) falls through to the cold path, whose
rate-limited key-miss refresh can fetch it, so a real gateway token is never refused for arriving first (log
`path=kid_refresh`). Cold, it
runs in the threadpool under `VERIFY_TIMEOUT_SECONDS`, well inside the gateway Reap client's 2000 ms budget; the fetch
it starts is single-flighted and warms the cache for the next call. The certs are pre-warmed at boot
(`prewarm_at_start`, main.app_lifespan).

LOGGING. Route label, agent id, credential class, verdict, whether a token was present, the dial, the outcome and the
milliseconds spent. NEVER the token, the API key, a JWT, the body, the idempotency key, a purchase id, an email or an
address. Verdicts: ok, missing, invalid, expired, wrong_audience, unconfigured, timeout, certs_unavailable (Google's
certs could not be had: our side, not the caller's), error (a bug here; fail closed). `expired` and `wrong_audience`
are read off the UNVERIFIED claims of a token the verifier already refused: a log label, never a decision.

THE VERIFIED IDENTITY is kept on `request.state` (`verified_identity`) so services/a2a_door_live_proof.py
`from_gateway` reuses it instead of verifying the same token twice.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import threading
import time
from collections import Counter
from typing import Any, Callable, Dict, Optional, Tuple

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from utils import gateway_oidc_auth

logger = logging.getLogger(__name__)

AGENT_PURCHASE_GATEWAY_ONLY_ENV = "AGENT_PURCHASE_GATEWAY_ONLY"
MODE_OFF, MODE_SHADOW, MODE_ENFORCE = "off", "shadow", "enforce"
MODES = (MODE_OFF, MODE_SHADOW, MODE_ENFORCE)

#: The header carrying the gateway's own identity token (NOT `Authorization`: there the agent's API key may ride).
#: The same header services/a2a_door_live_proof.py reads (`GATEWAY_IDENTITY_HEADER`; a test pins the two equal).
GATEWAY_IDENTITY_HEADER = "X-Pivota-Gateway-Identity"

#: The purchase verifier's audience env (utils/gateway_oidc_auth.py); read here ONLY to label a refused token's log
#: line `wrong_audience`. Never used to accept anything.
PURCHASE_AUDIENCE_ENV = "AGENT_PURCHASE_GATEWAY_OIDC_AUDIENCE"

#: The cold path's ceiling (certs not in hand: a fetch may be needed). The gateway's Reap client spends at most
#: 2000 ms on the WHOLE call; the check must leave the route most of it.
VERIFY_TIMEOUT_SECONDS = 0.8

REFUSAL_CODE = "gateway_required"
REFUSAL_MESSAGE = "purchases are made through the MCP endpoint"

VERDICT_OK = "ok"
VERDICTS = ("ok", "missing", "invalid", "expired", "wrong_audience", "unconfigured", "timeout",
            "certs_unavailable", "error")

#: `request.state` attributes (server-side only: nothing a caller sends reaches `request.state`).
_STATE_IDENTITY = "purchase_gateway_identity"
_STATE_VERDICT = "purchase_gateway_verdict"
_STATE_DEFERRED = "purchase_gateway_refusal_deferred"
#: Set with `_STATE_DEFERRED` and NEVER cleared: the request did not verify. Read at every open point.
_STATE_UNVERIFIED = "purchase_gateway_unverified"


# The verifier's refusal codes (gateway_oidc_auth `_Refused.code`) and the verdict each one is.
_CODE_VERDICTS = {
    "empty_token": "missing",
    "purchase_identity_unconfigured": "unconfigured",
    "audience_env_unset": "unconfigured",
    "allowlist_env_unset": "unconfigured",
    "bad_aud": "wrong_audience",
    "certs_unavailable": "certs_unavailable",
    "certs_fetch_rate_limited": "certs_unavailable",
    "certs_unusable": "certs_unavailable",
    "certs_not_warm": "certs_unavailable",
}


# ── the dial ─────────────────────────────────────────────────────────────────────────────────────────────────

_warn_lock = threading.Lock()
_warn_last: Dict[str, float] = {}
_WARN_INTERVAL_SECONDS = 60.0


def _warn_once_per_interval(key: str, message: str, *args: Any) -> None:
    now = time.monotonic()
    with _warn_lock:
        last = _warn_last.get(key)
        if last is not None and (now - last) < _WARN_INTERVAL_SECONDS:
            return
        if len(_warn_last) > 64:
            _warn_last.clear()
        _warn_last[key] = now
    logger.warning(message, *args)


def mode() -> str:
    """The dial, read now. Unset or `off` is off; an unknown value is off too, and says so."""
    raw = (os.getenv(AGENT_PURCHASE_GATEWAY_ONLY_ENV) or "").strip().lower()
    if raw in ("", MODE_OFF):
        return MODE_OFF
    if raw in (MODE_SHADOW, MODE_ENFORCE):
        return raw
    # The value is operator configuration, not caller input: naming it (bounded) is what makes the line useful.
    shown = "".join(ch if ch.isprintable() else "?" for ch in raw[:32])
    _warn_once_per_interval(f"mode:{shown}", "purchase_gateway_channel: unknown %s=%r; treated as off",
                            AGENT_PURCHASE_GATEWAY_ONLY_ENV, shown)
    return MODE_OFF


# ── the verdict ──────────────────────────────────────────────────────────────────────────────────────────────

def _identity_token(request: Request) -> str:
    try:
        return str(request.headers.get(GATEWAY_IDENTITY_HEADER) or "").strip()
    except Exception:  # noqa: BLE001 - a header bag we cannot read is no identity
        return ""


def credential_class(request: Request) -> str:
    """Which credential authenticated the agent: `checkout_token`, `agent_key` or `other` (an internal trusted key,
    or none we can name). Read from which headers are PRESENT, in get_agent_context's own order; never their values."""
    try:
        headers = request.headers
        if headers.get("x-checkout-token"):
            return "checkout_token"
        if getattr(request.state, "agent_internal_trusted_key", False):
            return "other"
        if headers.get("x-api-key") or str(headers.get("authorization") or "").lower().startswith("bearer "):
            return "agent_key"
    except Exception:  # noqa: BLE001 - a label must never fail a request
        pass
    return "other"


def _unverified_claims(token: str) -> Dict[str, Any]:
    try:
        segment = token.split(".")[1]
        value = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)).decode("utf-8"))
    except Exception:  # noqa: BLE001 - unreadable claims are simply no label
        return {}
    return value if isinstance(value, dict) else {}


def _label_verify_failure(token: str) -> str:
    """A LABEL for a token the verifier refused (`verify_failed`): read off its UNVERIFIED claims, never a decision."""
    claims = _unverified_claims(token)
    exp = claims.get("exp")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool) and \
            exp + gateway_oidc_auth.CLOCK_SKEW_SECONDS < time.time():
        return "expired"
    expected = gateway_oidc_auth.normalize_audience(os.getenv(PURCHASE_AUDIENCE_ENV))
    if expected and claims.get("aud") != expected:
        return "wrong_audience"
    return "invalid"


def _verify_cache_only(token: str) -> Dict[str, Any]:
    with gateway_oidc_auth.certs_cache_only():
        return gateway_oidc_auth.verify_purchase_gateway_identity(token)


#: Cache-only refusals that a fetch could answer: the warm document lacks the token's key (Google published a new
#: one), or the document went cold between `certs_warm()` and the verification.
_FETCH_COULD_ANSWER = frozenset({"unknown_kid", "certs_not_warm"})

PATH_WARM, PATH_COLD, PATH_KID_REFRESH = "warm", "cold", "kid_refresh"


async def _verify_cold(token: str) -> Dict[str, Any]:
    return await asyncio.wait_for(
        run_in_threadpool(gateway_oidc_auth.verify_purchase_gateway_identity, token), timeout=VERIFY_TIMEOUT_SECONDS)


async def verify(token: str) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """(verdict, identity, path). The identity only for `ok`; the path (`warm`, `cold`, `kid_refresh`) once a token
    reached the verifier. Never raises.

    Warm certs: verified ON THE LOOP in cache-only mode, which cannot reach the network (no threadpool hop, no wait).
    A cache-only refusal a fetch could answer (`_FETCH_COULD_ANSWER`) then takes the cold path (`kid_refresh`): the
    blocking verifier's own rate-limited key-miss refresh, in the threadpool. Cold: in the threadpool, under
    `VERIFY_TIMEOUT_SECONDS`."""
    path: Optional[str] = None
    try:
        # Unconfigured first: it refuses every call whatever was sent, and the log line says whether a token was.
        if not gateway_oidc_auth.purchase_gateway_identity_enabled():
            return "unconfigured", None, None
        if not token:
            return "missing", None, None
        if gateway_oidc_auth.certs_warm():
            path = PATH_WARM
            try:
                identity = _verify_cache_only(token)
            except Exception as exc:  # noqa: BLE001 - re-raised below unless a fetch could answer it
                if getattr(exc, "code", None) not in _FETCH_COULD_ANSWER:
                    raise
                path = PATH_KID_REFRESH
                identity = await _verify_cold(token)
        else:
            path = PATH_COLD
            identity = await _verify_cold(token)
    except asyncio.TimeoutError:
        return "timeout", None, path
    except Exception as exc:  # noqa: BLE001 - FAIL CLOSED: anything but a verified identity is no identity
        code = getattr(exc, "code", None)
        if not isinstance(code, str):
            return "error", None, path
        if code == "verify_failed":
            return _label_verify_failure(token), None, path
        return _CODE_VERDICTS.get(code, "invalid"), None, path
    if not isinstance(identity, dict):
        return "error", None, path
    return VERDICT_OK, identity, path


# ── counting ─────────────────────────────────────────────────────────────────────────────────────────────────

_counts_lock = threading.Lock()
_counts: Counter = Counter()

try:  # the house pattern (observability/*_metrics.py): a Prometheus counter when the client is installed and on
    if os.getenv("PROMETHEUS_METRICS_ENABLED", "true").lower() != "true":  # pragma: no cover
        raise ImportError("metrics disabled")
    from prometheus_client import Counter as _PromCounter  # type: ignore

    try:
        _prom_calls = _PromCounter(
            "agent_purchase_gateway_channel_total",
            "Purchase-opening POSTs by route, dial, gateway identity verdict and outcome.",
            ["route", "mode", "verdict", "outcome"],
        )
    except ValueError:  # registered already (a module re-import)
        from prometheus_client import REGISTRY  # type: ignore

        _prom_calls = getattr(REGISTRY, "_names_to_collectors", {}).get("agent_purchase_gateway_channel_total")
except Exception:  # noqa: BLE001 - metrics are optional
    _prom_calls = None


def _count(route: str, current: str, verdict: str, outcome: str) -> None:
    with _counts_lock:
        _counts[(route, current, verdict, outcome)] += 1
    if _prom_calls is not None:
        try:
            _prom_calls.labels(route=route, mode=current, verdict=verdict, outcome=outcome).inc()
        except Exception:  # noqa: BLE001
            pass


def verdict_counts() -> Dict[Tuple[str, str, str, str], int]:
    """(route, mode, verdict, outcome) -> calls, in this process."""
    with _counts_lock:
        return dict(_counts)


def _reset_for_test() -> None:
    with _counts_lock:
        _counts.clear()
    with _warn_lock:
        _warn_last.clear()


# ── the refusal ──────────────────────────────────────────────────────────────────────────────────────────────

def gateway_required() -> HTTPException:
    return HTTPException(status_code=403, detail={"error": REFUSAL_CODE, "message": REFUSAL_MESSAGE})


def verified_identity(state: Any) -> Optional[Dict[str, Any]]:
    """The gateway identity this request's dependency verified, or None (not verified, or the dial is off)."""
    identity = getattr(state, _STATE_IDENTITY, None) if state is not None else None
    return identity if isinstance(identity, dict) else None


def refusal_pending(request: Request) -> bool:
    """A create's deferred refusal is waiting for its replay lookup."""
    return getattr(request.state, _STATE_DEFERRED, None) is True


def unverified(request: Request) -> bool:
    """The request's gateway identity did not verify under enforce (deferred), whether or not it was settled since."""
    return getattr(request.state, _STATE_UNVERIFIED, None) is True


def refuse_at_open_point(request: Request, *, route: str) -> None:
    """FAIL CLOSED where a purchase is opened: a request whose identity did not verify (enforce) never gets past here,
    whatever path led to it. In today's code the settle after the key lookup has already refused it, so this firing
    means a path skipped the settle: logged as its own outcome."""
    if not unverified(request):
        return
    verdict = str(getattr(request.state, _STATE_VERDICT, "") or "")
    _count(route, MODE_ENFORCE, verdict, "refused_at_open_point")
    logger.warning("purchase_gateway_channel route=%s verdict=%s mode=%s outcome=refused_at_open_point",
                   route, verdict, MODE_ENFORCE)
    raise gateway_required()


def settle_deferred(request: Request, *, route: str, callers_purchase: bool) -> None:
    """A create's deferred refusal, settled once its replay lookup has answered. `callers_purchase`: the lookup found
    the purchase the caller's own key opened (a replay, or the conflict naming it), which is answered as before;
    anything else raises the 403 now. A no-op unless a refusal is pending, and settled at most once per request."""
    if not refusal_pending(request):
        return
    setattr(request.state, _STATE_DEFERRED, False)
    verdict = str(getattr(request.state, _STATE_VERDICT, "") or "")
    outcome = "replayed_without_gateway" if callers_purchase else "refused_after_replay_lookup"
    _count(route, MODE_ENFORCE, verdict, outcome)
    logger.warning("purchase_gateway_channel route=%s verdict=%s mode=%s outcome=%s",
                   route, verdict, MODE_ENFORCE, outcome)
    if not callers_purchase:
        raise gateway_required()


# ── the dependency ───────────────────────────────────────────────────────────────────────────────────────────

def require_gateway_channel(route: str, *, agent_context: Any,
                            defer_for_replay: bool = False) -> Callable[..., Any]:
    """The dependency for one purchase-opening POST, handed straight to FastAPI: `Depends(require_gateway_channel(...))`.
    `route` is a short label for the log line; `agent_context` is the route's own agent dependency, already handed to
    FastAPI (`Depends(get_agent_context)`: tests/test_route_functions_called_directly.py), depended on so that this
    runs after it and reuses its (cached) result.
    `defer_for_replay`: the two creates (see the module docstring)."""

    async def _require_gateway_channel(request: Request, context: Any = agent_context) -> None:
        current = mode()
        if current == MODE_OFF:
            return
        started = time.perf_counter()
        token = _identity_token(request)
        verdict, identity, path = await verify(token)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        setattr(request.state, _STATE_VERDICT, verdict)
        if identity is not None:
            setattr(request.state, _STATE_IDENTITY, identity)
        if verdict == VERDICT_OK:
            outcome = "pass"
        elif current == MODE_SHADOW:
            outcome = "would_refuse"
        elif defer_for_replay:
            outcome = "deferred"
            setattr(request.state, _STATE_DEFERRED, True)
            setattr(request.state, _STATE_UNVERIFIED, True)
        else:
            outcome = "refused"
        _count(route, current, verdict, outcome)
        # WARNING: production drops module INFO, and this line is the shadow's whole output.
        logger.warning(
            "purchase_gateway_channel route=%s agent_id=%s credential=%s verdict=%s token=%s mode=%s outcome=%s "
            "path=%s ms=%d",
            route, str(getattr(context, "agent_id", "") or "")[:64], credential_class(request), verdict,
            "present" if token else "absent", current, outcome, path or "none", elapsed_ms,
        )
        if outcome == "refused":
            raise gateway_required()

    return _require_gateway_channel


_DEPENDENCY_QUALNAME = "require_gateway_channel.<locals>._require_gateway_channel"


def channel_route(call: Any) -> Optional[str]:
    """The route label of a dependency `require_gateway_channel` built, or None for any other callable. For the
    route-coverage test: a route carries the gate when one of its dependencies answers here."""
    if getattr(call, "__qualname__", None) != _DEPENDENCY_QUALNAME or getattr(call, "__module__", None) != __name__:
        return None
    cells = dict(zip(call.__code__.co_freevars, call.__closure__ or ()))
    route = cells.get("route")
    return route.cell_contents if route is not None else None


# ── the boot hook ────────────────────────────────────────────────────────────────────────────────────────────

def prewarm_at_start() -> Optional[threading.Thread]:
    """main.app_lifespan: fetch Google's certs once on a daemon thread when either gateway identity is configured, so
    the first purchase after a deploy verifies from a warm cache. None (nothing started) when neither is."""
    try:
        if not (gateway_oidc_auth.gateway_identity_enabled()
                or gateway_oidc_auth.purchase_gateway_identity_enabled()):
            return None
        return gateway_oidc_auth.start_certs_prewarm()
    except Exception as exc:  # noqa: BLE001 - a pre-warm must never stop the boot
        logger.warning("gateway identity certs pre-warm not started: %s", type(exc).__name__)
        return None
