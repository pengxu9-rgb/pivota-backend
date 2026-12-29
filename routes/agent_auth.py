"""
Agent 认证中间件
处理 API Key 验证、速率限制和使用追踪
"""

from fastapi import HTTPException, Security, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.security import APIKeyHeader
from typing import Optional, Dict, Any
import asyncio
import time
from datetime import datetime

from config.platform import pytest_bypass_allowed
from services.url_pilot_registry import BUYER_ENDPOINTS, PREPARE_PATH, gemini_agent, reserved as url_agent
from db.agents import (
    agent_is_active,
    get_agent_by_key,
    AgentAuthLookupTransientError,
    get_agent,
    check_rate_limit,
    check_daily_quota,
    log_agent_usage,
    update_agent_stats
)
from utils.logger import logger
from utils.secret_fingerprint import secret_fingerprint
from utils.transient_errors import db_busy_http_exception
import os
import base64
import hashlib
import hmac
import re
import json


# API Key Header
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
checkout_token_header = APIKeyHeader(name="X-Checkout-Token", auto_error=False)
bearer_scheme = HTTPBearer(auto_error=False)

_INTERNAL_TRUSTED_KEY_ENV_NAMES = (
    "SHOP_GATEWAY_AGENT_API_KEY",
    "PIVOTA_API_KEY",
    "PIVOTA_BACKEND_AGENT_API_KEY",
    "PIVOTA_AGENT_API_KEY",
)


def _parse_internal_trusted_api_keys() -> tuple[str, ...]:
    keys: list[str] = []
    for env_name in _INTERNAL_TRUSTED_KEY_ENV_NAMES:
        value = str(os.getenv(env_name, "") or "").strip()
        if value:
            keys.append(value)
    extra_keys = str(os.getenv("AGENT_INTERNAL_TRUSTED_API_KEYS", "") or "").strip()
    if extra_keys:
        for token in extra_keys.replace("\n", ",").split(","):
            key = str(token or "").strip()
            if key:
                keys.append(key)
    deduped: list[str] = []
    for key in keys:
        if key not in deduped:
            deduped.append(key)
    return tuple(deduped)


_INTERNAL_TRUSTED_API_KEYS = _parse_internal_trusted_api_keys()


def _is_internal_trusted_api_key(api_key: Optional[str]) -> bool:
    candidate = str(api_key or "").strip()
    if not candidate or not _INTERNAL_TRUSTED_API_KEYS:
        return False
    # Bytes, not str: a constant-time compare of two str raises TypeError on a non-ASCII
    # character, and header values are decoded as latin-1, so one byte >= 0x80 in a key would
    # raise out of every caller of this helper instead of being "not a trusted key".
    candidate_bytes = candidate.encode("utf-8", "surrogatepass")
    for trusted_key in _INTERNAL_TRUSTED_API_KEYS:
        if hmac.compare_digest(candidate_bytes, str(trusted_key).encode("utf-8", "surrogatepass")):
            return True
    return False


def _build_internal_trusted_agent(api_key: str) -> Dict[str, Any]:
    key_hash = hashlib.sha256(str(api_key or "").encode("utf-8")).hexdigest()[:16]
    return {
        "agent_id": f"agent_internal_trusted_{key_hash}",
        "agent_name": "Internal Trusted Agent",
        "allowed_merchants": None,
        "is_active": True,
        "metadata": {
            "auth_source": "internal_trusted_key",
            "api_key_hash": key_hash,
        },
    }


_AGENT_API_KEY_RE = re.compile(r"^ak_(live_)?[0-9a-f]{64}$")
#: The partner sandbox's ONLY key shape (design N72GzumjqaW8h7SCE96jt7 step 5, mirrored from the
#: gateway): the developer portal's test-environment keys. Accepted only under PIVOTA_ENV=sandbox,
#: where live-shaped keys are refused; every other environment keeps _AGENT_API_KEY_RE unchanged.
_SANDBOX_AGENT_API_KEY_RE = re.compile(r"^ak_test_[0-9a-f]{64}$")


def agent_api_key_format_ok(api_key: str) -> bool:
    """THE external agent-key format rule, for every reader (get_agent_context, the internal
    introspect, the issuing-agent lookups, the gateway router's money gate).

    Outside the sandbox: ``ak_<64 hex>`` or ``ak_live_<64 hex>``, exactly as before. Under
    PIVOTA_ENV=sandbox: ``ak_test_<64 hex>`` only. A live key is refused there, so a prod key pasted
    into a sandbox call fails on format before any lookup, and a test key stays refused everywhere
    else."""
    from config.platform import is_sandbox

    if is_sandbox():
        return bool(_SANDBOX_AGENT_API_KEY_RE.match(api_key))
    return bool(_AGENT_API_KEY_RE.match(api_key))

#: Agent identities that are PIVOTA'S OWN SERVICES, not agents a link can be issued to (ADR-025 D1).
#: agent_982b1ea2df866206 ("Pivota Shopping") owns the gateway's PIVOTA_API_KEY: confirmed on
#: 2026-09-24 by hashing the gateway secret in prod and matching api_keys. The gateway sends that
#: key for the MCP get_offers door and for cached search results, which are shared across callers,
#: so without this every such link would be credited to the gateway itself. The backend has no
#: internal-trusted key configured, so that key takes the ordinary agent path.
#: The code list is the floor: ISSUING_AGENT_EXCLUDED_AGENT_IDS can only ADD ids, never replace
#: these, so a wiped environment cannot switch the exclusion off.
_ISSUING_EXCLUDED_AGENT_IDS_DEFAULT = frozenset({"agent_982b1ea2df866206"})
_ISSUING_EXCLUDED_AGENT_IDS_ENV = "ISSUING_AGENT_EXCLUDED_AGENT_IDS"
_issuing_exclusions_logged: set = set()


def issuing_excluded_agent_ids() -> frozenset:
    extra = {
        part.strip()
        for part in str(os.getenv(_ISSUING_EXCLUDED_AGENT_IDS_ENV) or "").replace("\n", ",").split(",")
        if part.strip()
    }
    # A voucher (issuing_voucher_agent_ids) is always excluded too: a service that vouches for others
    # must never be credited itself, or its own key would win before its header is read.
    return _ISSUING_EXCLUDED_AGENT_IDS_DEFAULT | frozenset(extra) | issuing_voucher_agent_ids()


def request_api_key(request: Optional[Request]) -> Optional[str]:
    """The API key a request carries in X-API-Key, or as `Authorization: Bearer <key>`."""
    if request is None:
        return None
    key = (request.headers.get("x-api-key") or "").strip()
    if key:
        return key
    auth = (request.headers.get("authorization") or "").strip()
    scheme, _, credentials = auth.partition(" ")
    if scheme.lower() == "bearer" and credentials.strip():
        return credentials.strip()
    return None


async def resolve_issuing_agent_id(api_key: Optional[str]) -> Optional[str]:
    """The agent a link is issued to, from the caller's OWN API key (ADR-025 D1). Never raises.

    The same lookup get_agent_context uses (get_agent_by_key, cached per key), without its rate
    limit, quota or stats: this runs on a request that has already been admitted, only to name
    the agent on a click record.

    None, meaning "not bound to one agent", for:
      * no key, or a key that is not an agent key;
      * an INTERNAL trusted key (PIVOTA_API_KEY and friends). Its synthetic
        agent_internal_trusted_<hash> is a service, not an agent. The gateway sends it on purpose
        for cached search results, which are shared across callers and must stay agent-less;
      * an unknown, inactive or unreadable agent. A lookup failure must never break the link
        being served, and a wrong agent is worse than none;
      * one of Pivota's own service agents (issuing_excluded_agent_ids), such as the one the
        gateway's own key belongs to.

    No request field or header can name the agent: only the key the caller authenticated with.
    """
    candidate = str(api_key or "").strip()
    if not candidate or _is_internal_trusted_api_key(candidate):
        return None
    if not agent_api_key_format_ok(candidate):
        return None
    try:
        agent = await get_agent_by_key(candidate)
    except Exception as exc:  # noqa: BLE001 -- the link is still served; its click is agent-less
        logger.warning(f"[AgentAuth] issuing-agent lookup failed: {type(exc).__name__}")
        return None
    if not agent_is_active(agent):
        return None
    agent_id = str(agent.get("agent_id") or "").strip()
    if agent_id and agent_id in issuing_excluded_agent_ids():
        if agent_id not in _issuing_exclusions_logged:
            _issuing_exclusions_logged.add(agent_id)
            logger.warning(f"[AgentAuth] issuing agent {agent_id} is a Pivota service; its links are issued agent-less")
        return None
    return agent_id or None



#: The service agents whose SIGNED assertion (X-Pivota-Issuing-Agent) may name another agent: the
#: gateway's own agent, whose key its MCP commerce kernel sends upstream. Deliberately NOT
#: issuing_excluded_agent_ids(): excluding an agent (a QA key on a laptop, say) must stop it being
#: credited, never make it a voucher. The env var can only ADD vouchers, never remove the default.
_ISSUING_VOUCHER_AGENT_IDS_DEFAULT = frozenset({"agent_982b1ea2df866206"})
_ISSUING_VOUCHER_AGENT_IDS_ENV = "ISSUING_ASSERTION_VOUCHER_AGENT_IDS"


def issuing_voucher_agent_ids() -> frozenset:
    extra = {
        part.strip()
        for part in str(os.getenv(_ISSUING_VOUCHER_AGENT_IDS_ENV) or "").replace("\n", ",").split(",")
        if part.strip()
    }
    return _ISSUING_VOUCHER_AGENT_IDS_DEFAULT | frozenset(extra)


async def _is_service_caller(api_key: Optional[str]) -> bool:
    """Is this request authenticated as one of Pivota's own services allowed to vouch (the gateway)?

    Checked DIRECTLY, never inferred from resolve_issuing_agent_id returning None: None also means
    "no key", "unknown key" and "inactive agent", and none of those may vouch for anyone.
    """
    candidate = str(api_key or "").strip()
    if not candidate:
        return False
    if _is_internal_trusted_api_key(candidate):
        return True
    if not agent_api_key_format_ok(candidate):
        return False
    try:
        agent = await get_agent_by_key(candidate)
    except Exception:  # noqa: BLE001 -- an unreadable caller vouches for no one
        return False
    if not agent_is_active(agent):
        return False
    agent_id = str(agent.get("agent_id") or "").strip()
    return agent_id in issuing_voucher_agent_ids()


async def resolve_issuing_agent_for_request(
    api_key: Optional[str], assertion: Optional[str], *, op: str
) -> Optional[str]:
    """The agent a link is issued to: the caller's OWN key first, then, only when the caller is one of
    Pivota's own services, the agent that service VERIFIED and signed (X-Pivota-Issuing-Agent). Never
    raises.

    The second step exists for the MCP door: the gateway's commerce kernel calls upstream with its own
    service key, so its callers' keys never arrive here, and an MCP OAuth caller has none. Any other
    caller's assertion is ignored: an agent cannot vouch for another agent, and a request with no
    service identity cannot vouch at all. See services/issuing_agent_assertion.py for what the header
    must prove (MAC, op, freshness) and how its subject maps to an active, non-service agent.
    """
    return (await resolve_issuing_context_for_request(api_key, assertion, op=op)).agent_id


async def resolve_issuing_context_for_request(api_key: Optional[str], assertion: Optional[str], *, op: str):
    """resolve_issuing_agent_for_request, plus what the vouched-for caller says about itself that is
    NOT credit: for an MCP OAuth caller, the platform label of its OAuth client (analytics only; see
    services.issuing_agent_assertion.OAUTH_PLATFORM_KEY). Same trust order; never raises."""
    from services.issuing_agent_assertion import IssuingContext, resolve_asserted_issuing

    own = await resolve_issuing_agent_id(api_key)
    if own is not None or not assertion:
        return IssuingContext(agent_id=own)
    if not await _is_service_caller(api_key):
        return IssuingContext()
    return await resolve_asserted_issuing(assertion, op=op, excluded_agent_ids=issuing_excluded_agent_ids())

class AgentContext:
    """Agent 请求上下文"""
    def __init__(self, agent: Dict[str, Any], request: Request):
        self.agent = agent
        self.agent_id = agent["agent_id"]
        # Fallback: use 'name' if 'agent_name' is NULL
        self.agent_name = agent.get("agent_name") or agent.get("name") or "Unknown"
        raw_allowed_merchants = agent.get("allowed_merchants")
        allowed_merchants: Optional[list[str]] = None
        if raw_allowed_merchants is None:
            allowed_merchants = None
        elif isinstance(raw_allowed_merchants, list):
            allowed_merchants = [str(m).strip() for m in raw_allowed_merchants if str(m or "").strip()] or []
        elif isinstance(raw_allowed_merchants, str):
            try:
                parsed = json.loads(raw_allowed_merchants)
            except Exception:
                parsed = None
            if parsed is None:
                allowed_merchants = None
            elif isinstance(parsed, list):
                allowed_merchants = [str(m).strip() for m in parsed if str(m or "").strip()] or []
            else:
                # Fail closed if the DB contains an unexpected type.
                allowed_merchants = []
        else:
            allowed_merchants = []

        self.allowed_merchants = allowed_merchants
        self.request = request
        self.start_time = time.time()
        self.request_id = None
        
    @property
    def response_time_ms(self) -> int:
        """计算响应时间（毫秒）"""
        return int((time.time() - self.start_time) * 1000)
    
    def can_access_merchant(self, merchant_id: str) -> bool:
        """检查是否可以访问指定商户"""
        if self.allowed_merchants is None:
            return True  # null = 允许访问所有商户
        return merchant_id in self.allowed_merchants


def has_no_merchant_scope(context: Any) -> bool:
    """True when the agent's merchant allowlist is an EMPTY list: it may act for NO merchant.

    `allowed_merchants` None means every merchant; a list means only those, and an empty list
    means none (a new self-serve key starts there, routes/agent_account.py). Search lanes that
    fall back to "all merchants" when no scope is named must ask this first, or `[]` reads as
    "unrestricted" there while `can_access_merchant` reads it as "nothing".
    """
    allowed = getattr(context, "allowed_merchants", None)
    if not isinstance(allowed, list):
        return False
    return not any(str(m or "").strip() for m in allowed)


# A non-transient lookup failure has a distinct response on search routes.
# All routes retain the same bounded retry for database contention.
_CATALOG_SEARCH_ROUTES = frozenset({
    ("GET", "/agent/v1/products/search"),
    ("GET", "/agent/v1/beauty/products/search"),
    ("POST", "/agent/v2/products/search"),
    ("POST", "/agent/internal/products/search"),
})
_CATALOG_AUTH_SOURCES = frozenset({
    "api_keys", "agent_api_keys", "agent_api_keys_sha256", "agent_api_keys_md5",
    "cache_hit", "cache_miss_cached", "not_found", "redacted_marker_refused",
    "legacy_auto", "legacy_fallback", "error", "error_transient",
})


async def _lookup_key_with_retry(api_key: str, metrics: Dict[str, Any], *, url_endpoint=False) -> Optional[Dict[str, Any]]:
    """Retry only a transient agent-key read, once. Never switch credential sources."""
    options = {"allow_url_agent": True} if url_endpoint else {}
    try:
        return await get_agent_by_key(api_key, metrics_out=metrics, **options)
    except AgentAuthLookupTransientError:
        logger.warning("[AgentAuth] transient DB state during API key lookup; retrying once")
        await asyncio.sleep(0.05)
        metrics.clear()
    return await get_agent_by_key(api_key, metrics_out=metrics, **options)


async def _catalog_key_lookup(
    request: Request, api_key: str, metrics: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Distinguish a failed lookup from an authoritative credential miss."""
    started = time.perf_counter()
    try:
        agent = await _lookup_key_with_retry(api_key, metrics)
    except HTTPException:
        raise
    except Exception as exc:
        # Never log the exception or credentials. An unavailable lookup cannot
        # establish a caller's permissions and must not trigger another source.
        agent = None
        metrics["auth_source"] = (
            "error_transient" if isinstance(exc, AgentAuthLookupTransientError) else "error"
        )
    source = metrics.get("auth_source")
    if not isinstance(source, str) or source not in _CATALOG_AUTH_SOURCES:
        source = "unknown"
    cached = metrics.get("auth_cache_hit") is True
    elapsed = int((time.perf_counter() - started) * 1000)
    metrics.update(auth_source=source, auth_cache_hit=cached, auth_lookup_ms=elapsed)
    if source in {"error", "error_transient"}:
        outcome = "unavailable"
    elif not agent:
        outcome = "not_found"
    else:
        outcome = "active" if agent_is_active(agent) else "inactive"

    request.state.agent_auth_lookup_outcome = outcome
    if outcome != "active":
        logger.warning(
            "catalog_auth_lookup auth_source=%s cache_hit=%s outcome=%s",
            source, cached, outcome,
        )
    if outcome == "unavailable":
        request.state.agent_auth_source = source
        request.state.agent_auth_cache_hit = cached
        request.state.agent_auth_lookup_ms = elapsed
        request.state.agent_auth_total_ms = elapsed
        if source == "error_transient":
            # Preserve the common retry contract. Only this lookup failed before
            # access was established, so do not treat every busy DB as a denial.
            busy = db_busy_http_exception()
            busy.detail["code"] = "CATALOG_BUSY"
            busy.headers["Cache-Control"] = "no-store"
            raise busy
        raise HTTPException(
            status_code=503,
            detail={"code": "CATALOG_AUTH_UNAVAILABLE", "retriable": False},
            headers={"Cache-Control": "no-store"},
        )
    return agent


async def get_agent_context(
    request: Request,
    api_key: Optional[str] = Security(api_key_header),
    bearer: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
    checkout_token: Optional[str] = Security(checkout_token_header),
) -> AgentContext:
    """
    验证 Agent API Key 并返回上下文
    
    这是主要的认证函数，所有 Agent API 都应该使用这个依赖
    """
    
    dep_started = time.perf_counter()

    # 0. Checkout token auth (preferred for embedded checkout / shared UI)
    if checkout_token:
        context = await _get_agent_context_from_checkout_token(request, checkout_token)

        # Apply the same rate/quota guards at the agent_id level.
        rate_started = time.perf_counter()
        rate_ok, current, limit = await check_rate_limit(
            context.agent_id,
            rate_limit=(context.agent.get("rate_limit") if isinstance(context.agent, dict) else None),
        )
        try:
            request.state.agent_rate_limit_check_ms = max(0, int((time.perf_counter() - rate_started) * 1000))
        except Exception:
            pass
        if not rate_ok:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded: {current}/{limit} requests per minute",
                headers={
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Remaining": str(max(0, limit - current)),
                    "X-RateLimit-Reset": str(int(time.time()) + 60),
                },
            )

        quota_started = time.perf_counter()
        quota_ok, used, quota = await check_daily_quota(
            context.agent_id,
            daily_quota=(context.agent.get("daily_quota") if isinstance(context.agent, dict) else None),
        )
        try:
            request.state.agent_daily_quota_check_ms = max(0, int((time.perf_counter() - quota_started) * 1000))
        except Exception:
            pass
        if not quota_ok:
            raise HTTPException(
                status_code=429,
                detail=f"Daily quota exceeded: {used}/{quota} requests",
                headers={
                    "X-Quota-Limit": str(quota),
                    "X-Quota-Remaining": str(max(0, quota - used)),
                    "X-Quota-Reset": "00:00 UTC",
                },
            )

        # Best-effort stats update; do not block the request on a hot row lock.
        try:
            asyncio.create_task(update_agent_stats(context.agent_id, increment_requests=1))
        except Exception:
            pass
        try:
            request.state.agent_id = context.agent_id
            # The ENFORCED limit for this agent, for RateLimitMiddleware to
            # publish as X-RateLimit-*. Recorded only on the authenticated path:
            # the middleware runs before auth and must not invent a number for
            # callers who never got here. See middleware/rate_limiter.py.
            request.state.agent_authenticated = True
            request.state.agent_rate_limit_limit = limit
            request.state.agent_rate_limit_used = current
            request.state.agent_dependency_total_ms = max(0, int((time.perf_counter() - dep_started) * 1000))
        except Exception:
            pass
        logger.info(f"Agent {context.agent_name} authenticated via checkout token for {request.url.path}")
        return context

    # 1. 从 X-API-Key 或 Authorization: Bearer 中提取 API Key
    if not api_key and bearer and bearer.scheme.lower() == "bearer":
        api_key = bearer.credentials

    if not api_key:
        raise HTTPException(
            status_code=401,
            detail="Missing API Key. Please provide X-API-Key header"
        )

    # Test-only bypass: allow unit tests to use a placeholder API key without
    # hitting the database or enforcing rate/quota logic. Fails closed on ANY
    # DEPLOYED host — staging included — as well as anything resolving to
    # production; since #1900 the gate is `not (is_deployed() or
    # is_production())`, and since the Cloud Run **Jobs** markers were added it
    # covers job containers too. See config.platform.pytest_bypass_allowed.
    if (
        api_key in {"test-agent-key", "test-api-key"}
        and pytest_bypass_allowed(bypass_name="the agent test-key bypass")
    ):
        agent = {
            "agent_id": "agent_test",
            "agent_name": "Test Agent",
            "allowed_merchants": None,
            "is_active": True,
        }
        context = AgentContext(agent, request)
        try:
            request.state.agent_id = context.agent_id
            request.state.agent_authenticated = True
            request.state.agent_dependency_total_ms = max(0, int((time.perf_counter() - dep_started) * 1000))
        except Exception:
            pass
        return context

    internal_trusted_api_key = _is_internal_trusted_api_key(api_key)
    if internal_trusted_api_key:
        agent = _build_internal_trusted_agent(api_key)
        context = AgentContext(agent, request)
        try:
            request.state.agent_id = context.agent_id
            request.state.agent_auth_lookup_ms = 0
            request.state.agent_auth_cache_hit = False
            request.state.agent_authenticated = True
            request.state.agent_auth_source = "internal_trusted_key"
            request.state.agent_auth_total_ms = 0
            request.state.agent_rate_limit_check_ms = 0
            request.state.agent_daily_quota_check_ms = 0
            request.state.agent_internal_trusted_key = True
            request.state.agent_dependency_total_ms = max(0, int((time.perf_counter() - dep_started) * 1000))
        except Exception:
            pass
        logger.info(f"Internal trusted agent authenticated for {request.url.path}")
        return context

    # 2. 验证 API Key 格式（支持 ak_live_ 前缀）
    # 严格校验：ak_<64hex> 或 ak_live_<64hex>；PIVOTA_ENV=sandbox 下只接受 ak_test_<64hex>
    if not agent_api_key_format_ok(api_key):
        raise HTTPException(
            status_code=401,
            detail="Invalid API Key format"
        )

    # 3. 查找 Agent
    auth_started = time.perf_counter()
    auth_metrics: Dict[str, Any] = {}
    route = request.scope.get("route")
    route_path = route.path if hasattr(route, "path") else request.scope.get("path")
    catalog_search = (request.method, route_path) in _CATALOG_SEARCH_ROUTES
    if catalog_search:
        agent = await _catalog_key_lookup(request, api_key, auth_metrics)
    else:
        try:
            agent = await _lookup_key_with_retry(
                api_key, auth_metrics, url_endpoint=(request.method, route_path) in BUYER_ENDPOINTS
            )
        except AgentAuthLookupTransientError:
            raise db_busy_http_exception() from None
    try:
        request.state.agent_auth_lookup_ms = max(0, int(auth_metrics.get("auth_lookup_ms") or 0))
        request.state.agent_auth_cache_hit = bool(auth_metrics.get("auth_cache_hit") or False)
        request.state.agent_auth_source = str(auth_metrics.get("auth_source") or "")
        request.state.agent_auth_total_ms = max(0, int((time.perf_counter() - auth_started) * 1000))
        if not hasattr(request.state, "db_pool_wait_ms"):
            request.state.db_pool_wait_ms = 0
    except Exception:
        pass
    if not agent or (gemini_agent(agent.get("agent_id"))
                     and (request.method, route_path) != ("POST", PREPARE_PATH)):
        if not catalog_search:
            logger.warning(f"Invalid API key attempted: key={secret_fingerprint(api_key)}")
        raise HTTPException(
            status_code=401,
            detail="Invalid API Key"
        )
    
    # 4. 检查是否激活 (db.agents.agent_is_active: is_active, else status; NULL is active)
    if not agent_is_active(agent):
        raise HTTPException(
            status_code=403,
            detail="Agent is deactivated"
        )

    try:
        request.state.agent_id = agent["agent_id"]
    except Exception:
        pass

    # 5. 检查速率限制
    rate_started = time.perf_counter()
    rate_ok, current, limit = await check_rate_limit(
        agent["agent_id"],
        rate_limit=agent.get("rate_limit"),
    )
    try:
        request.state.agent_rate_limit_check_ms = max(0, int((time.perf_counter() - rate_started) * 1000))
    except Exception:
        pass
    if not rate_ok:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded: {current}/{limit} requests per minute",
            headers={
                "X-RateLimit-Limit": str(limit),
                "X-RateLimit-Remaining": str(max(0, limit - current)),
                "X-RateLimit-Reset": str(int(time.time()) + 60)
            }
        )

    # 6. 检查每日配额
    quota_started = time.perf_counter()
    quota_ok, used, quota = await check_daily_quota(
        agent["agent_id"],
        daily_quota=agent.get("daily_quota"),
    )
    try:
        request.state.agent_daily_quota_check_ms = max(0, int((time.perf_counter() - quota_started) * 1000))
    except Exception:
        pass
    if not quota_ok:
        raise HTTPException(
            status_code=429,
            detail=f"Daily quota exceeded: {used}/{quota} requests",
            headers={
                "X-Quota-Limit": str(quota),
                "X-Quota-Remaining": str(max(0, quota - used)),
                "X-Quota-Reset": "00:00 UTC"
            }
        )
    
    # 7. 创建上下文
    context = AgentContext(agent, request)
    # Only the normal verified API key path. Checkout tokens never acquire a broader purchase grant.
    context.purchase_api_key_verified = True
    try:
        request.state.agent_id = context.agent_id
        # See the note on the checkout-token path above: this is the per-agent
        # limit actually enforced, which the middleware publishes in place of the
        # global RATE_LIMIT_RPM it used to leak to unauthenticated callers.
        request.state.agent_authenticated = True
        request.state.agent_rate_limit_limit = limit
        request.state.agent_rate_limit_used = current
        request.state.agent_dependency_total_ms = max(0, int((time.perf_counter() - dep_started) * 1000))
    except Exception:
        pass
    
    # 8. 更新使用统计（异步，不阻塞）
    try:
        asyncio.create_task(update_agent_stats(agent["agent_id"], increment_requests=1))
    except Exception:
        pass
    
    logger.info(f"Agent {agent['agent_name']} authenticated for {request.url.path}")
    
    return context


def _base64url_decode(data: str) -> bytes:
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("utf-8"))


def _base64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("utf-8").rstrip("=")


def _constant_time_equals(a: str, b: str) -> bool:
    try:
        return hmac.compare_digest(str(a or ""), str(b or ""))
    except Exception:
        return False


def _checkout_token_secret() -> str:
    return (os.getenv("CHECKOUT_TOKEN_SECRET") or os.getenv("AGENT_CHECKOUT_TOKEN_SECRET") or "").strip()


def verify_checkout_token_claims(token: str) -> Dict[str, Any]:
    """Signature, expiry and agent_id of a checkout token; returns its payload or raises.

    The ONE verifier for tokens minted by routes.agent_checkout_intents.mint_checkout_token. The
    agent-API auth dependency below and the internal introspect endpoint the gateway calls
    (routes.agent_internal_auth) both go through it, so the two cannot drift on what "valid" means.
    It does not look the agent up; callers do that, because they answer a missing or deactivated
    agent differently (401/403 here, a verdict body there).
    """
    raw = (token or "").strip()
    if not raw:
        raise HTTPException(status_code=401, detail="Missing checkout token")

    secret = _checkout_token_secret()
    if not secret:
        raise HTTPException(status_code=500, detail="Checkout token secret is not configured")

    # Accept either:
    # - "<payload_b64url>.<sig_b64url>"
    # - "v1.<payload_b64url>.<sig_b64url>"
    parts = raw.split(".")
    if len(parts) == 2:
        payload_b64, sig = parts
    elif len(parts) == 3 and parts[0] == "v1":
        payload_b64, sig = parts[1], parts[2]
    else:
        raise HTTPException(status_code=401, detail="Invalid checkout token format")

    expected = _base64url_encode(hmac.new(secret.encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).digest())
    if not _constant_time_equals(sig, expected):
        raise HTTPException(status_code=401, detail="Invalid checkout token signature")

    try:
        payload_raw = _base64url_decode(payload_b64).decode("utf-8")
        payload = json.loads(payload_raw)
        if not isinstance(payload, dict):
            raise ValueError("payload is not an object")
        exp = int(payload.get("exp") or 0)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid checkout token payload")

    now = int(time.time())
    if exp and now > exp:
        raise HTTPException(status_code=401, detail="Checkout token expired")

    agent_id = str(payload.get("agent_id") or "").strip()
    if not agent_id or url_agent(agent_id):
        raise HTTPException(status_code=401, detail="Checkout token missing agent_id")

    return payload


async def _get_agent_context_from_checkout_token(request: Request, token: str) -> AgentContext:
    payload = verify_checkout_token_claims(token)
    agent_id = str(payload.get("agent_id") or "").strip()

    agent = await get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=401, detail="Invalid checkout token agent")

    # Normalize fields expected by AgentContext
    if "agent_name" not in agent and "name" in agent:
        agent["agent_name"] = agent["name"]
    if "allowed_merchants" not in agent:
        agent["allowed_merchants"] = None

    if not agent_is_active(agent):
        raise HTTPException(status_code=403, detail="Agent is deactivated")

    context = AgentContext(agent, request)

    # Restrict merchant access to the token's merchant_ids (when provided).
    token_merchants = payload.get("merchant_ids")
    if isinstance(token_merchants, list):
        token_merchants_norm = [str(m).strip() for m in token_merchants if str(m or "").strip()]
        if token_merchants_norm:
            if context.allowed_merchants is None:
                context.allowed_merchants = token_merchants_norm
            else:
                allowed = set(str(m).strip() for m in (context.allowed_merchants or []) if str(m or "").strip())
                context.allowed_merchants = [m for m in token_merchants_norm if m in allowed]

    # Attach raw token payload for downstream callers (best-effort; do not rely on it for PII).
    setattr(context, "checkout_token_payload", payload)

    await _enforce_checkout_token_route(request, payload)
    await _refuse_checkout_token_of_cancelled_order(request, payload)

    return context


# FIX_PLAN C-11 (CHECKOUT_CANCEL_UPSTREAM_ENABLED): the routes through which a hosted checkout page starts an order
# or a payment. A token bound to an order that was canceled may no longer call them; its read routes (tracking,
# prefill) and confirm-payment still answer, so the page can say why and a payment already made is still recorded.
_CHECKOUT_TOKEN_START_ROUTES = frozenset(
    {
        ("POST", "/agent/v1/orders/create"),
        ("POST", "/agent/v2/orders"),
        ("POST", "/agent/v1/payments"),
        ("POST", "/agent/v2/payments/checkout-sessions"),
    }
)


async def _refuse_checkout_token_of_cancelled_order(request: Request, payload: Dict[str, Any]) -> None:
    bound_order_id = str((payload or {}).get("order_id") or "").strip()
    if not bound_order_id:
        return
    from services.checkout_cancel_upstream import checkout_cancel_upstream_enabled, is_cancelled_order

    if not checkout_cancel_upstream_enabled():
        return
    method = str(getattr(request, "method", "") or "").upper()
    if (method, _matched_route_template(request)) not in _CHECKOUT_TOKEN_START_ROUTES:
        return
    from db.orders import get_order

    if is_cancelled_order(await get_order(bound_order_id)):
        raise HTTPException(
            status_code=409,
            detail={"error": "CHECKOUT_CANCELED", "message": "This checkout was canceled and can no longer be paid."},
        )


# The exact routes a checkout token may call: what the hosted checkout page uses, and nothing else.
# Matched on (method, route template), so a sibling route under the same prefix (the agent's order
# list or events, refund, cancel, another order's detail) is refused. Each value says where the
# route carries an order id: "path" is checked here against the token's own order; "body" is checked
# by the handler once it has loaded the order (ensure_checkout_token_order_access); None carries none.
# "catalog_group" / "catalog_product" are read-only catalog lookups, checked here against the products
# the token's own checkout concerns (checkout_token_may_read_catalog).
CHECKOUT_TOKEN_ROUTES: Dict[tuple, Optional[str]] = {
    ("POST", "/agent/v1/quotes/preview"): None,
    ("POST", "/agent/v1/orders/create"): None,
    ("POST", "/agent/v1/orders/payment-offer-evidence"): "body",
    ("POST", "/agent/v1/payments"): "body",
    ("POST", "/agent/v1/orders/{order_id}/confirm-payment"): "path",
    ("GET", "/agent/v1/orders/{order_id}/track"): "path",
    ("GET", "/agent/v1/checkout/prefill"): None,
    # The /agent/v2 equivalents the gateway's token-only invoke operations call (PIVOTA-Agent
    # CHECKOUT_TOKEN_INVOKE_OPERATIONS: preview_quote, create_order, submit_payment, get_order_status).
    # Same binding as their v1 twins. No search route: a token is not a catalog credential.
    ("POST", "/agent/v2/quotes/preview"): None,
    ("POST", "/agent/v2/orders"): None,
    ("POST", "/agent/v2/payments/checkout-sessions"): "body",
    ("GET", "/agent/v2/orders/{order_id}/tracking"): "path",
    # The catalog reads the gateway's offer rewrite makes inside a token-lane preview_quote or
    # create_order that carries an offer_id (PIVOTA-Agent rewriteCheckoutItemsForOfferSelection): the
    # product group behind the offer and its members' product detail. Read-only, and only for a group
    # that holds one of the token's own items, or a product of the token's merchant in such a group.
    ("GET", "/agent/v1/product-groups/{product_group_id}"): "catalog_group",
    ("GET", "/agent/v1/products/{merchant_id}/{product_id}"): "catalog_product",
}

_CHECKOUT_TOKEN_ROUTE_DENIED = "Checkout token not authorized for this endpoint"
_CHECKOUT_TOKEN_ORDER_DENIED = "Checkout token not authorized for this order"
_CHECKOUT_TOKEN_CATALOG_DENIED = "Checkout token not authorized for this product"
# A token's items come from one checkout; bound the lookups a forged-looking claim could fan out to.
_CHECKOUT_TOKEN_MAX_CATALOG_ITEMS = 25


def _matched_route_template(request: Request) -> Optional[str]:
    route = None
    try:
        route = request.scope.get("route")
    except Exception:
        route = None
    template = getattr(route, "path_format", None) or getattr(route, "path", None)
    return str(template) if template else None


def checkout_token_may_use_order(payload: Any, order: Optional[Dict[str, Any]]) -> bool:
    """Whether a checkout token is bound to this order.

    The token belongs to one agent and one checkout session (its intent). The order must be that
    agent's, and be either the order the intent was minted for (`order_id` claim) or one created
    under this token (orders/create stamps the token's `intent_id` on it). No order, no binding.
    """
    if not isinstance(payload, dict) or not isinstance(order, dict):
        return False
    token_agent = str(payload.get("agent_id") or "").strip()
    if not token_agent or str(order.get("agent_id") or "").strip() != token_agent:
        return False
    order_id = str(order.get("order_id") or "").strip()
    bound_order_id = str(payload.get("order_id") or "").strip()
    if bound_order_id and order_id == bound_order_id:
        return True
    token_intent = str(payload.get("intent_id") or "").strip()
    if not token_intent:
        return False
    metadata = order.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except Exception:
            metadata = None
    if not isinstance(metadata, dict):
        return False
    return str(metadata.get("intent_id") or "").strip() == token_intent


def ensure_checkout_token_order_access(context: Any, order: Optional[Dict[str, Any]]) -> None:
    """403 when the caller is a checkout token and `order` is not the token's own (or missing).

    API-key callers pass through unchanged. Handlers that take the order id in the body call this
    right after loading the order, before any not-found answer, so a token cannot probe order ids.
    """
    payload = getattr(context, "checkout_token_payload", None)
    if payload is None:
        return
    if not checkout_token_may_use_order(payload, order):
        raise HTTPException(status_code=403, detail=_CHECKOUT_TOKEN_ORDER_DENIED)


def _checkout_token_item_products(payload: Any) -> set:
    """(merchant_id, product_id) of the token's own checkout items, limited to its merchant_ids."""
    if not isinstance(payload, dict):
        return set()
    merchants = {
        str(m or "").strip() for m in (payload.get("merchant_ids") or []) if str(m or "").strip()
    } if isinstance(payload.get("merchant_ids"), list) else set()
    pairs = set()
    items = payload.get("items") if isinstance(payload.get("items"), list) else []
    for item in items[:_CHECKOUT_TOKEN_MAX_CATALOG_ITEMS]:
        if not isinstance(item, dict):
            continue
        merchant_id = str(item.get("merchant_id") or "").strip()
        product_id = str(item.get("product_id") or "").strip()
        if merchant_id and product_id and merchant_id in merchants:
            pairs.add((merchant_id, product_id))
    return pairs


async def _checkout_token_item_group_ids(item_products: set) -> set:
    """The product groups that hold one of the token's items. Any read failure binds nothing."""
    from db.database import database

    group_ids = set()
    try:
        for merchant_id, product_id in sorted(item_products):
            rows = await database.fetch_all(
                """
                SELECT DISTINCT product_group_id
                FROM product_group_members
                WHERE merchant_id = :merchant_id AND platform_product_id = :product_id
                """,
                {"merchant_id": merchant_id, "product_id": product_id},
            )
            for row in rows or []:
                group_id = str(dict(row).get("product_group_id") or "").strip()
                if group_id:
                    group_ids.add(group_id)
    except Exception:
        logger.warning("checkout token catalog binding: product group lookup failed", exc_info=True)
        return set()
    return group_ids


async def checkout_token_may_read_catalog(payload: Any, kind: str, path_params: Dict[str, Any]) -> bool:
    """Whether a checkout token may make this read-only catalog lookup.

    catalog_group: the group holds one of the token's own items.
    catalog_product: the product is one of the token's items, or a product of the token's merchant in
    a group that holds one of them (the offer's other listings of the same product).
    """
    item_products = _checkout_token_item_products(payload)
    if not item_products:
        return False
    if kind == "catalog_group":
        group_id = str(path_params.get("product_group_id") or "").strip()
        return bool(group_id) and group_id in await _checkout_token_item_group_ids(item_products)
    if kind != "catalog_product":
        return False
    merchant_id = str(path_params.get("merchant_id") or "").strip()
    product_id = str(path_params.get("product_id") or "").strip()
    if not merchant_id or not product_id:
        return False
    if (merchant_id, product_id) in item_products:
        return True
    token_merchants = {m for m, _ in item_products}
    if merchant_id not in token_merchants:
        return False
    group_ids = await _checkout_token_item_group_ids(item_products)
    if not group_ids:
        return False
    from db.database import database

    try:
        for group_id in sorted(group_ids):
            row = await database.fetch_one(
                """
                SELECT 1 AS hit
                FROM product_group_members
                WHERE product_group_id = :group_id
                  AND merchant_id = :merchant_id
                  AND platform_product_id = :product_id
                LIMIT 1
                """,
                {"group_id": group_id, "merchant_id": merchant_id, "product_id": product_id},
            )
            if row:
                return True
    except Exception:
        logger.warning("checkout token catalog binding: member lookup failed", exc_info=True)
    return False


async def _enforce_checkout_token_route(request: Request, payload: Dict[str, Any]) -> None:
    """A checkout token reaches only CHECKOUT_TOKEN_ROUTES, and an order-id route only for its order.

    Applies to every checkout token, whatever its `scopes` claim: the one minter
    (routes.agent_checkout_intents) issues them for the hosted checkout page only.
    """
    method = str(getattr(request, "method", "") or "").upper()
    template = _matched_route_template(request)
    if not template or (method, template) not in CHECKOUT_TOKEN_ROUTES:
        raise HTTPException(status_code=403, detail=_CHECKOUT_TOKEN_ROUTE_DENIED)
    kind = CHECKOUT_TOKEN_ROUTES[(method, template)]
    if kind in ("catalog_group", "catalog_product"):
        path_params = getattr(request, "path_params", None) or {}
        if not await checkout_token_may_read_catalog(payload, kind, path_params):
            raise HTTPException(status_code=403, detail=_CHECKOUT_TOKEN_CATALOG_DENIED)
        return
    if kind != "path":
        return
    order_id = str((getattr(request, "path_params", None) or {}).get("order_id") or "").strip()
    order = None
    if order_id:
        from db.orders import get_order

        order = await get_order(order_id)
    if not checkout_token_may_use_order(payload, order):
        raise HTTPException(status_code=403, detail=_CHECKOUT_TOKEN_ORDER_DENIED)


async def require_merchant_access(
    merchant_id: str,
    context: AgentContext = Depends(get_agent_context)
) -> AgentContext:
    """
    验证 Agent 是否可以访问指定商户
    
    使用方式：
    ```python
    @router.get("/merchant/{merchant_id}/products")
    async def get_products(
        merchant_id: str,
        context: AgentContext = Depends(lambda m_id=merchant_id, ctx=Depends(get_agent_context): require_merchant_access(m_id, ctx))
    ):
        ...
    ```
    """
    if not context.can_access_merchant(merchant_id):
        raise HTTPException(
            status_code=403,
            detail=f"Agent not authorized to access merchant {merchant_id}"
        )
    return context


async def log_agent_request(
    context: AgentContext,
    status_code: int,
    merchant_id: Optional[str] = None,
    order_id: Optional[str] = None,
    order_amount: Optional[float] = None,
    error_message: Optional[str] = None,
    order_created: bool = False,
):
    """记录 Agent 请求（通常在响应后调用）

    `order_id` is logged on the usage row for any order-scoped call (get_order, tracking,
    confirm-payment). Only `order_created=True` — passed by the order CREATE route alone — adds to
    agents.total_orders / total_gmv (O-07: reads were counting as orders).
    """
    
    # 获取请求信息
    request = context.request

    call = dict(
        agent_id=context.agent_id,
        endpoint=str(request.url.path),
        method=request.method,
        status_code=status_code,
        response_time_ms=context.response_time_ms,
        merchant_id=merchant_id,
        order_id=order_id,
        order_amount=order_amount,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        error_message=error_message,
    )

    # ONE ROW PER REQUEST: under /agent/v1 UsageLoggerMiddleware writes the request's row, so this
    # call adds its fields to that row instead of inserting a second one (middleware/usage_logger.py).
    from middleware.usage_logger import usage_log_slot

    slot = usage_log_slot(request)
    if slot is not None:
        request_id = slot.record_handler_call(call, writer=log_agent_usage)
    else:
        # 记录使用日志
        request_id = await log_agent_usage(**call)
    
    context.request_id = request_id
    
    # 如果创建了订单，更新统计 — a create only; a read of an existing order is not an order.
    if order_created and order_id and status_code < 400:
        await update_agent_stats(
            context.agent_id,
            increment_orders=1,
            add_gmv=order_amount or 0
        )
    
    return request_id


# ============================================================================
# 速率限制装饰器（可选使用）
# ============================================================================

from functools import wraps
from typing import Callable


def rate_limited(max_calls: int = 10, window_seconds: int = 60):
    """
    装饰器：对特定端点添加额外的速率限制
    
    使用方式：
    ```python
    @router.post("/expensive-operation")
    @rate_limited(max_calls=5, window_seconds=60)
    async def expensive_operation(context: AgentContext = Depends(get_agent_context)):
        ...
    ```
    """
    def decorator(func: Callable) -> Callable:
        # 存储每个 agent 的调用记录
        call_records: Dict[str, list] = {}
        
        @wraps(func)
        async def wrapper(*args, **kwargs):
            # 获取 context（假设它在 kwargs 中）
            context = kwargs.get("context")
            if not context or not isinstance(context, AgentContext):
                return await func(*args, **kwargs)
            
            agent_id = context.agent_id
            now = time.time()
            
            # 清理过期记录
            if agent_id in call_records:
                call_records[agent_id] = [
                    t for t in call_records[agent_id] 
                    if now - t < window_seconds
                ]
            else:
                call_records[agent_id] = []
            
            # 检查是否超限
            if len(call_records[agent_id]) >= max_calls:
                raise HTTPException(
                    status_code=429,
                    detail=f"Rate limit for this operation: {max_calls} calls per {window_seconds} seconds"
                )
            
            # 记录本次调用
            call_records[agent_id].append(now)
            
            # 执行原函数
            return await func(*args, **kwargs)
        
        return wrapper
    return decorator
