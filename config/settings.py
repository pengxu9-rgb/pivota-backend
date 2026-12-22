"""
Configuration settings for Pivota Infrastructure
"""
import logging
import os
from typing import Mapping, Optional
from urllib.parse import urlparse
from pydantic_settings import BaseSettings

from config.platform import is_deployed, is_production

logger = logging.getLogger(__name__)

# The value jwt_secret_key falls back to when JWT_SECRET_KEY is unset. Named so
# the boot guard below can reject it by identity rather than by re-typing it.
DEFAULT_JWT_SECRET_KEY = "your-super-secret-key"

# RFC 7518 §3.2: an HMAC key for HS256 must be at least as long as the hash
# output (32 bytes). PyJWT emits InsecureKeyLengthWarning below this; we refuse
# outright on a real server.
JWT_SECRET_MIN_LENGTH = 32

DEFAULT_PUBLIC_API_BASE_URL = "https://api.pivota.cc"
LEGACY_PUBLIC_API_HOSTS = {
    "web-production-fedb.up.railway.app",
    "pivota-backend-production.up.railway.app",
}


def _normalize_public_url(value: Optional[str]) -> str:
    return str(value or "").strip().rstrip("/")


def _is_local_public_host(value: str) -> bool:
    try:
        host = (urlparse(value).hostname or "").strip().lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "0.0.0.0", "localhost"}


def _is_legacy_public_api_host(value: str) -> bool:
    try:
        host = (urlparse(value).hostname or "").strip().lower()
    except Exception:
        return False
    return host in LEGACY_PUBLIC_API_HOSTS


def resolve_public_api_base_url(env: Optional[Mapping[str, str]] = None) -> str:
    """``env`` defaults to os.environ (every caller); the sandbox guard passes its own mapping so it
    checks the exact URL this returns there (SF2)."""
    source = os.environ if env is None else env
    for candidate in (
        source.get("PUBLIC_API_BASE_URL"),
        source.get("PUBLIC_BASE_URL"),
        source.get("APP_URL"),
        source.get("BASE_URL"),
        DEFAULT_PUBLIC_API_BASE_URL,
    ):
        normalized = _normalize_public_url(candidate)
        if (
            normalized
            and not _is_local_public_host(normalized)
            and not _is_legacy_public_api_host(normalized)
        ):
            return normalized
    return DEFAULT_PUBLIC_API_BASE_URL

def _deal_flag(name: str) -> bool:
    """A deal-lane flag (ADR-027): on only for "true", any case. Everything else, garbage included, is off."""
    return (os.getenv(name) or "").strip().lower() == "true"


def _deal_int(name: str, *, default: int, low: int, high: int) -> int:
    """A deal-lane limit: `default` unless the env holds an integer within [low, high]."""
    try:
        value = int((os.getenv(name) or "").strip())
    except ValueError:
        return default
    return value if low <= value <= high else default


class Settings(BaseSettings):
    """Application settings"""
    
    # Database
    # PostgreSQL only - no SQLite fallback
    database_url: str = os.getenv("DATABASE_URL", "")
    
    # Redis (optional, for shared rate limiting)
    redis_url: Optional[str] = os.getenv("REDIS_URL")

    # Rate limiting
    rate_limit_rpm: int = int(os.getenv("RATE_LIMIT_RPM", "1000"))
    rate_limit_window_seconds: int = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
    
    # API Keys
    stripe_secret_key: Optional[str] = os.getenv("STRIPE_SECRET_KEY")
    stripe_webhook_secret: Optional[str] = os.getenv("STRIPE_WEBHOOK_SECRET")
    stripe_billing_webhook_secret: Optional[str] = os.getenv("STRIPE_BILLING_WEBHOOK_SECRET")
    
    adyen_api_key: Optional[str] = os.getenv("ADYEN_API_KEY")
    adyen_merchant_account: Optional[str] = os.getenv("ADYEN_MERCHANT_ACCOUNT", "WoopayECOM")
    adyen_webhook_secret: Optional[str] = os.getenv("ADYEN_WEBHOOK_SECRET")
    adyen_webhook_username: Optional[str] = os.getenv("ADYEN_WEBHOOK_USERNAME", "adyen_webhook_user")
    adyen_webhook_password: Optional[str] = os.getenv("ADYEN_WEBHOOK_PASSWORD")
    
    # Shopify
    shopify_access_token: Optional[str] = os.getenv("SHOPIFY_ACCESS_TOKEN")
    shopify_store_url: Optional[str] = os.getenv("SHOPIFY_STORE_URL")
    shopify_client_id: Optional[str] = os.getenv("SHOPIFY_CLIENT_ID")
    shopify_client_secret: Optional[str] = os.getenv("SHOPIFY_CLIENT_SECRET")
    shopify_redirect_uri: Optional[str] = os.getenv("SHOPIFY_REDIRECT_URI")
    # Needed for: product sync + creating manual sale/refund records on orders
    # + read-only Shopify discount node sync.
    # Note: webhook subscription requires `write_webhooks`.
    shopify_scopes: str = os.getenv(
        "SHOPIFY_SCOPES",
        "read_products,read_orders,read_fulfillments,write_orders,write_webhooks,read_discounts",
    )
    # App Store (public) distribution scope set: read-only sync + optimization +
    # AI-readiness. MUST exactly match the scopes declared in shopify.app.toml
    # Includes Web Pixel activation (`write_pixels`, `read_customer_events`).
    # Requesting any scope NOT declared in the app config (e.g. write_webhooks)
    # makes Shopify reject the OAuth authorize request with a 400, which fails the
    # "authenticates after install" automated review check. Compliance/GDPR
    # webhooks are declared in the toml and managed by Shopify, so they do NOT
    # need write_webhooks here. Deliberately EXCLUDES write_orders too, so the
    # public listing stays a read-only merchant tool. The full `shopify_scopes`
    # (with write_orders + write_webhooks) stays for custom/headless installs.
    shopify_appstore_scopes: str = os.getenv(
        "SHOPIFY_APPSTORE_SCOPES",
        "read_products,read_orders,read_fulfillments,read_discounts,write_pixels,read_customer_events",
    )

    # --- Dual Shopify app credentials -------------------------------------
    # App A = "Pivota" (public / App Store distribution): read-only merchant tool.
    # App B = "Pivota Merchant" (custom / headless): keeps write_orders.
    # All default to the existing single creds, so behavior is unchanged until
    # the SHOPIFY_HEADLESS_* envs are set and App B is repointed.
    shopify_appstore_client_id: Optional[str] = os.getenv(
        "SHOPIFY_APPSTORE_CLIENT_ID", os.getenv("SHOPIFY_CLIENT_ID")
    )
    shopify_appstore_client_secret: Optional[str] = os.getenv(
        "SHOPIFY_APPSTORE_CLIENT_SECRET", os.getenv("SHOPIFY_CLIENT_SECRET")
    )
    shopify_appstore_redirect_uri: Optional[str] = os.getenv(
        "SHOPIFY_APPSTORE_REDIRECT_URI", os.getenv("SHOPIFY_REDIRECT_URI")
    )
    shopify_headless_client_id: Optional[str] = os.getenv(
        "SHOPIFY_HEADLESS_CLIENT_ID", os.getenv("SHOPIFY_CLIENT_ID")
    )
    shopify_headless_client_secret: Optional[str] = os.getenv(
        "SHOPIFY_HEADLESS_CLIENT_SECRET", os.getenv("SHOPIFY_CLIENT_SECRET")
    )
    shopify_headless_redirect_uri: Optional[str] = os.getenv(
        "SHOPIFY_HEADLESS_REDIRECT_URI", os.getenv("SHOPIFY_REDIRECT_URI")
    )
    shopify_headless_scopes: str = os.getenv(
        "SHOPIFY_HEADLESS_SCOPES",
        "read_products,read_orders,read_fulfillments,read_discounts,write_webhooks,write_orders,write_pixels,read_customer_events",
    )

    # Wix
    wix_api_key: Optional[str] = os.getenv("WIX_API_KEY")
    wix_store_url: Optional[str] = os.getenv("WIX_STORE_URL")

    # Checkout.com
    checkout_success_url: str = os.getenv("CHECKOUT_SUCCESS_URL", "https://agents.pivota.cc/checkout/success")
    checkout_cancel_url: str = os.getenv("CHECKOUT_CANCEL_URL", "https://agents.pivota.cc/checkout/cancel")
    
    # Metrics feature flag
    metrics_query_version: str = os.getenv("METRICS_QUERY_VERSION", "legacy")  # legacy | new
    partner_rev_share_use_v2: bool = (
        os.getenv("PARTNER_REV_SHARE_USE_V2", "false").lower() == "true"
    )

    # Nightly backfill guard
    enable_nightly_psp_id_backfill: bool = os.getenv("ENABLE_NIGHTLY_PSP_ID_BACKFILL", "false").lower() == "true"
    
    # Platform Onboarding v2 (EPIC-1/2/3)
    platform_onboarding_v2_enabled: bool = os.getenv("FEATURE_PLATFORM_ONBOARDING_V2", "false").lower() == "true"
    # Import an uploaded Amazon/Temu catalog report as soon as it is uploaded. Off: the import writes products_cache,
    # and agent_shop_gateway's cache_global_fallback serves its newest rows from ANY merchant, approved or not.
    platform_catalog_report_import_enabled: bool = (
        os.getenv("FEATURE_PLATFORM_CATALOG_REPORT_IMPORT", "false").lower() == "true"
    )
    
    # Agent Center V1 (shared runtime for Demand Test / SKU Match / Offer
    # Execution / Checkout Verification / GMV Attribution agents).
    # state_backend is reserved for a future swap from "db" to a separate
    # store; "db" is the only supported value today.
    agent_center_state_backend: str = os.getenv("AGENT_CENTER_STATE_BACKEND", "db")
    enable_internal_demo_fixtures: bool = (
        os.getenv("ENABLE_INTERNAL_DEMO_FIXTURES", "false").lower() == "true"
    )
    enable_internal_production_validation: bool = (
        os.getenv("ENABLE_INTERNAL_PRODUCTION_VALIDATION", "false").lower() == "true"
    )
    # When true, demand-test runs that would normally call Gemini via
    # PIVOTA-Agent fall back to deterministic stub responses. V1 ships with
    # this on by default; flip to "false" once GEMINI_API_KEY is wired in
    # PIVOTA-Agent and prompts have been calibrated.
    pivota_agent_center_mock_gemini: bool = (
        os.getenv("PIVOTA_AGENT_CENTER_MOCK_GEMINI", "true").lower() == "true"
    )
    # PIVOTA-Agent /internal/agent-center/llm-probe endpoint URL +
    # shared-secret. Required in production; in dev with the secret unset
    # the demand-test runner falls back to local mock findings without
    # making any HTTP call.
    pivota_agent_internal_url: str = os.getenv(
        "PIVOTA_AGENT_INTERNAL_URL",
        # Pivota-owned name, not the PaaS hostname: this default outlives the
        # Railway -> Cloud Run move, which is then a DNS change only.
        "https://gateway.pivota.cc",
    )
    # Shared secret with PIVOTA-Agent's /internal/agent-center/llm-probe.
    # Three candidate env vars in priority order:
    #
    #   1. PROMOTIONS_ADMIN_KEY — already set on both pivota-backend and
    #      PIVOTA-Agent for admin/ops routes (utils/auth.py +
    #      migrate_promotions_to_backend.js). Reusing it eliminates any
    #      operational burden — the V1 BD-report path just works as
    #      soon as the new code ships.
    #   2. AGENT_API_KEY        — gateway-proxy + agent-commerce convention.
    #   3. PIVOTA_AGENT_INTERNAL_API_KEY — V1 dedicated name; backward compat.
    #
    # Mirrors the priority chain in PIVOTA-Agent's requireInternalKey
    # middleware so a key set on either name on the upstream + the same
    # name on the backend results in matching auth.
    pivota_agent_internal_api_key: Optional[str] = (
        os.getenv("PROMOTIONS_ADMIN_KEY")
        or os.getenv("AGENT_API_KEY")
        or os.getenv("PIVOTA_AGENT_INTERNAL_API_KEY")
    )
    # P5.8.5: Pivota backend's own base URL, used by the
    # pivota_internal_retrieval verifier (P5.3) to hit the
    # GET /products/{sig_id} resolver from within the worker.
    # Unlike pivota_agent_internal_url (which points OUT to the
    # upstream PIVOTA-Agent), this points back into THIS service
    # so the verifier can confirm canonical-sig consistency from
    # the same instance / pod.
    #
    # On Railway use http://${RAILWAY_PRIVATE_DOMAIN}:8000 (private
    # networking; cheaper + lower latency than going through the
    # public domain). Setting to empty string DISABLES the verifier
    # — the run_pivota_internal_retrieval verifier returns
    # blocked:not_configured rather than retry-storming against a
    # bogus URL.
    pivota_backend_internal_url: Optional[str] = (
        os.getenv("PIVOTA_BACKEND_INTERNAL_URL")
    )

    # Grounded buyer-intent probes run 2 sequential searches and can take
    # ~60-110s. 120s gives headroom; async fire-and-poll means this no longer
    # affects a user-facing request. Env-overridable.
    agent_center_llm_probe_timeout_s: float = float(
        os.getenv("AGENT_CENTER_LLM_PROBE_TIMEOUT_S", "120")
    )

    # Deepseek V4 multi-LLM probe (PR-3a). When DEEPSEEK_API_KEY is
    # configured, the backend can probe Deepseek directly (bypassing
    # the upstream PIVOTA-Agent codex stack) for any audit that
    # passes provider="deepseek". Lets us ship multi-LLM coverage
    # in backend Python without waiting for codex round-trip.
    deepseek_api_key: Optional[str] = os.getenv("DEEPSEEK_API_KEY")
    deepseek_api_base_url: str = os.getenv(
        "DEEPSEEK_API_BASE_URL", "https://api.deepseek.com",
    )
    # Default model — override per-environment if Deepseek releases a
    # newer V4 successor. V3.1 is currently the most-capable Deepseek
    # chat model with native function-calling + structured-output
    # support, which the probe relies on for predictable JSON outputs.
    deepseek_model: str = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")

    # Strategic brief synthesis (per-SKU Wave 1). Default generator = Gemini
    # Flash (founder call 2026-07-03): far better instruction adherence than
    # DeepSeek on the brief's strict grounding rules (no forbidden words, no
    # competitor-lack claims, only evidence entities), which is what drove the
    # rich↔deterministic-fallback flip. Key-aware: falls back to DeepSeek when
    # the Gemini key is absent (see _resolve_brief_provider).
    strategic_brief_provider: str = os.getenv("STRATEGIC_BRIEF_PROVIDER", "gemini")
    strategic_brief_model: str = os.getenv("STRATEGIC_BRIEF_MODEL", "")

    # Stage-1 LLM prompt generation (extract_winnable_prompts): ON by default —
    # deterministic templates alone can't produce the specific value-prop
    # discovery prompts a long-tail brand can actually win. Kill switch per env.
    # Provider/model are SEPARATE from the strategic brief so prompt-generation
    # models can be A/B compared in prod without touching brief quality
    # (fallback chain: PROMPT_GEN_* -> STRATEGIC_BRIEF_* -> provider default).
    prompt_gen_enabled: bool = (
        os.getenv("AUDIT_LLM_PROMPT_GEN_ENABLED", "true").lower() == "true"
    )
    # Deep Landscape Scan tier (~80 prompts/SKU/provider vs standard 40) — OFF
    # by default: it's a 2× probe multiplier on runs already near the lease
    # limit, so it stays dark until the staging load test + VODANA pilot pass
    # (deep-tier spec 2026-07-21). With the flag off, a deep launch option
    # falls back to a standard run rather than failing.
    audit_deep_tier_enabled: bool = (
        os.getenv("AUDIT_DEEP_TIER_ENABLED", "false").lower() == "true"
    )
    # Default generator = Gemini Flash (founder call 2026-07-03): stronger
    # Korean + more consistent output language than deepseek on K-beauty PDPs,
    # cheap, and the key is already provisioned (content-brief agent). When the
    # Gemini key is missing, extract_winnable_prompts falls back to the
    # strategic-brief provider chain rather than silently disabling.
    prompt_gen_provider: str = os.getenv("PROMPT_GEN_PROVIDER", "gemini")
    prompt_gen_model: str = os.getenv("PROMPT_GEN_MODEL", "")

    # Gemini for backend-direct (ungrounded) synthesis — shares the key the
    # content-brief executor already uses; model is the low-cost flash tier.
    gemini_api_key: str = (
        os.getenv("GEMINI_API_KEY", "") or os.getenv("PIVOTA_GEMINI_API_KEY", "")
    )
    gemini_synthesis_model: str = os.getenv(
        "GEMINI_SYNTHESIS_MODEL", "gemini-2.5-flash"
    )
    # Vertex AI cutover — see services/vertex_gemini.py. OFF by default: this
    # flag redirects every backend Gemini call from the AI Studio endpoint +
    # GEMINI_API_KEY to Vertex + ADC, so usage bills the GCP project (the point
    # being the promotional credits). Staged per env because merges to main
    # auto-deploy prod, and both transports stay live for instant rollback.
    vertex_ai_enabled: bool = (
        os.getenv("VERTEX_AI_ENABLED", "false").lower() == "true"
    )
    vertex_project_id: str = os.getenv("GOOGLE_CLOUD_PROJECT", "")
    # "global" is also valid, and carries higher quota than any single region.
    vertex_location: str = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    strategic_brief_enabled: bool = (
        os.getenv("STRATEGIC_BRIEF_ENABLED", "false").lower() == "true"
    )
    # Phase 2b — LLM attribute extractor (services/llm_attribute_extractor.py).
    # OFF by default: a staged rollout. When on, it runs ONLY for SKUs the
    # lexicon can't serve (profile.attribute_strategy == llm_extractor, i.e.
    # electronics/generic, or a lexicon miss) — the beauty happy path never calls
    # it. Provider/model fall back to the prompt-gen chain when unset.
    attribute_extractor_enabled: bool = (
        os.getenv("AUDIT_ATTRIBUTE_EXTRACTOR_ENABLED", "false").lower() == "true"
    )
    attribute_extractor_provider: str = os.getenv("ATTRIBUTE_EXTRACTOR_PROVIDER", "")
    attribute_extractor_model: str = os.getenv("ATTRIBUTE_EXTRACTOR_MODEL", "")
    # Raised 900 -> 4000: the extractor emits {"attributes":[{class_name,value,
    # span}...]} where each span is a verbatim page excerpt, so a rich
    # electronics/audio SKU overflows 900 tokens, the JSON truncates, and the
    # parser silently returns [] (the extractor contributes nothing). A real
    # HaptiFit SKU needed ~2000 output tokens; 4000 gives headroom.
    attribute_extractor_max_tokens: int = int(
        os.getenv("ATTRIBUTE_EXTRACTOR_MAX_TOKENS", "4000")
    )
    # Per-merchant scoping for the extractor rollout. Comma-separated merchant_ids.
    # NON-EMPTY -> the extractor runs ONLY for these merchants (even with the flag
    # on) — the safe way to pilot on one merchant (Mojawa) without touching prod
    # electronics/thin traffic. EMPTY -> no merchant restriction (the flag alone
    # governs), preserving Phase-2b behavior.
    attribute_extractor_merchants_raw: str = os.getenv(
        "AUDIT_ATTRIBUTE_EXTRACTOR_MERCHANTS", ""
    )

    @property
    def attribute_extractor_merchants(self) -> set:
        return {
            m.strip()
            for m in (self.attribute_extractor_merchants_raw or "").split(",")
            if m.strip()
        }
    openai_api_key: Optional[str] = os.getenv("OPENAI_API_KEY")
    openai_model: str = os.getenv("OPENAI_MODEL", "gpt-4.1")
    anthropic_api_key: Optional[str] = os.getenv("ANTHROPIC_API_KEY")
    anthropic_model: str = os.getenv(
        "ANTHROPIC_MODEL", "claude-3-5-sonnet-latest"
    )

    # SerpAPI — deterministic web search for the BD social-intel probes.
    # The 3 social probes (own presence / KOL / competitive) replaced
    # Gemini's discretionary `google_search` grounding (which a 2026-05-14
    # diagnostic proved returns 0 chunks 12/15 calls) with a real search
    # API + Gemini-as-extractor. When SERPAPI_API_KEY is unset the social
    # search client returns no results and the probes degrade to
    # "ungrounded" — they never fabricate. See services/social_search_client.py.
    serpapi_api_key: Optional[str] = os.getenv("SERPAPI_API_KEY")
    serpapi_base_url: str = os.getenv("SERPAPI_BASE_URL", "https://serpapi.com")

    # Platform Orders ACP Integration — RETIRED (ADR-021). The external
    # pivota-acp service is gone; ACP checkout runs in-process
    # (services/acp_checkout_session_service). FEATURE_PLATFORM_ORDERS_ACP and
    # the PLATFORM_ORDERS_ACP_{URL,TOKEN,WEBHOOK_SECRET} settings that addressed
    # and authenticated it were removed with their last consumers.
    #
    # Base URL for the checkout_url returned by the IN-PROCESS ACP session layer
    # (services/acp_checkout_session_service). The session's checkout_url is
    # `{base}/{session_id}`. Replaces the retired pivota-acp service's
    # `{acp_url}/checkout/{id}` (which pointed at a route that never existed on
    # that service).
    agent_acp_checkout_url_base: str = os.getenv(
        "AGENT_ACP_CHECKOUT_URL_BASE",
        "https://agents.pivota.cc/checkout/acp",
    )

    # --- P-T2.2: Tier-2 in-chat protocol checkout kill-switch --------------
    # Two fail-closed gates on the real charge path for the agentic-commerce
    # protocol lane (ACP/UCP/AP2). They ONLY affect protocol-tier charges; the
    # live redirect floor + existing REST/hosted flows (protocol_name="rest")
    # are never touched. See services/agent_checkout_kill_switch.py.
    #
    # agent_checkout_strict: the protective guard. ON by default and stays on
    #   unless explicitly disabled — an absent/blank env is treated as ON
    #   (fail-closed). When ON, a protocol-tier charge is allowed only if
    #   submit_payment is also enabled. When explicitly OFF (dev only), the
    #   guard is bypassed.
    # agent_submit_payment_enabled: the ceiling. OFF by default — a protocol
    #   charge cannot execute until this is explicitly turned on (P-T2.3
    #   canary), and only while strict is ON.
    agent_checkout_strict: bool = (
        os.getenv("AGENT_CHECKOUT_STRICT", "true").strip().lower()
        not in {"false", "0", "off", "no"}
    )
    agent_submit_payment_enabled: bool = (
        os.getenv("SUBMIT_PAYMENT", "false").strip().lower()
        in {"true", "1", "on", "yes"}
    )
    # agent_submit_payment_merchants: the canary scope. Comma-separated merchant
    # ids; when NON-EMPTY, a protocol-tier charge is allowed only for a merchant
    # on this list (even with submit_payment ON) — so the first live flip opens
    # exactly one merchant by construction, not everyone. EMPTY (default) = no
    # per-merchant restriction (submit_payment governs globally). Never widens
    # access on its own: it can only further restrict an already-enabled ceiling.
    agent_submit_payment_merchants: frozenset[str] = frozenset(
        m.strip() for m in os.getenv("SUBMIT_PAYMENT_MERCHANTS", "").split(",") if m.strip()
    )
    # P-T2.3.2 test-mode capture canary. When ON, an ACP-tier charge that the
    # kill-switch already permits may run against a TEST-MODE PSP by bypassing the
    # live-readiness gate — but ONLY in this lane, and ONLY up to a hard amount
    # cap. Default OFF: production ACP charges still require a live PSP. This is
    # what lets a test-mode Stripe key transact for the canary without weakening
    # any real flow (the "system blocks test keys" unblock).
    agent_acp_test_capture: bool = (
        os.getenv("AGENT_ACP_TEST_CAPTURE", "false").strip().lower()
        in {"true", "1", "on", "yes"}
    )
    agent_acp_test_max_cents: int = int(
        os.getenv("AGENT_ACP_TEST_MAX_CENTS", "500") or "500"
    )
    # P-T2.3.5 live-capture canary. Graduates the proven test-mode ACP capture to
    # a REAL live-money off-session charge. Deliberately a SEPARATE, stricter gate
    # from the test lane — its own default-off master switch, its own required
    # per-merchant allowlist, and its own (low) amount cap — so turning on the test
    # canary can never imply live money. A live capture engages ONLY when the
    # kill-switch already permits, allow_live is ON, AND the merchant is on
    # AGENT_ACP_LIVE_CAPTURE_MERCHANTS (empty = no merchant can go live; the master
    # switch alone is inert). Requires a real live PSP + a real buyer payment token
    # (the test pm_card_visa default is refused on the live lane).
    agent_acp_allow_live_capture: bool = (
        os.getenv("AGENT_ACP_ALLOW_LIVE_CAPTURE", "false").strip().lower()
        in {"true", "1", "on", "yes"}
    )
    # ADR-021 follow-up note (2026-08-11): the LIVE-CAPTURE ALLOWLIST MECHANISM
    # is deliberately KEPT — empty allowlist = no merchant can take live money,
    # so removing it would WIDEN access, not clean it. What ADR-021's "clean the
    # stale flag" means operationally: scrub retired test-rig merchant ids from
    # the deployed env VALUE before ever flipping AGENT_ACP_ALLOW_LIVE_CAPTURE
    # on (as of 2026-08-11 prod holds one stale entry with the master switch
    # off, i.e. inert).
    # #1308: stored as a raw string + parsed in a property (mirrors
    # phase_c_enabled_markets) so pydantic-settings never tries to JSON-decode a
    # frozenset from the env — a bare comma value (`merch_a,merch_b`) used to crash
    # settings load / crash-loop the app. Tolerates a bare comma list AND a legacy
    # JSON-array value (`["merch_a"]`), so no value can crash load.
    agent_acp_live_capture_merchants_raw: str = os.getenv("AGENT_ACP_LIVE_CAPTURE_MERCHANTS", "")

    @property
    def agent_acp_live_capture_merchants(self) -> frozenset:
        raw = (self.agent_acp_live_capture_merchants_raw or "").strip()
        if not raw:
            return frozenset()
        if raw.startswith("["):
            try:
                import json
                return frozenset(str(x).strip() for x in json.loads(raw) if str(x).strip())
            except Exception:
                pass  # fall through to comma-split for a malformed array
        return frozenset(m.strip() for m in raw.split(",") if m.strip())

    agent_acp_live_max_cents: int = int(
        os.getenv("AGENT_ACP_LIVE_MAX_CENTS", "200") or "200"
    )

    # P1 delegated-token design (PR-A): local enforcement of the ACP delegate
    # allowance registry (`acp_delegate_allowances`) on the completion path.
    # Default OFF, and OFF means byte-for-byte today's behavior: a `vt_` token
    # is not looked up at all and dies where it already dies (the Stripe adapter
    # refuses a non-`pm_` on the live lane, and substitutes the test PM on the
    # test lane). Flag ON adds a fail-closed pre-claim check of the recorded
    # allowance (existence → session → merchant → currency → amount → expiry)
    # plus the single-use CAS bind at claim time. It is defense-in-depth, never
    # the only enforcement: the PSP enforces token scoping authoritatively.
    # `pm_` (and a future `spt_`) tokens are untouched in both flag states.
    acp_delegate_allowance_registry_enabled: bool = (
        os.getenv("ACP_DELEGATE_ALLOWANCE_REGISTRY_ENABLED", "false").strip().lower()
        in {"true", "1", "on", "yes"}
    )

    # P1 delegated-token design (PR-B): the Stripe SharedPaymentToken (`spt_`)
    # capture lane. Stripe is the delegated-payment vault — OpenAI vaults the
    # buyer's card there and hands the MERCHANT (merchant of record) a
    # single-use, amount-capped, merchant-scoped token, which Stripe enforces
    # (`usage_limits{currency, max_amount, expires_at}` + deactivation after
    # use) at confirmation. This flag gates ONLY the adapter branch that charges
    # such a token. It authorizes nothing on its own: it composes with (never
    # replaces) the kill-switch chain, the test/live key lane guards and the
    # AGENT_ACP_*_MAX_CENTS caps.
    # Default OFF, and OFF means byte-for-byte today's behavior for an `spt_`
    # token: the test lane substitutes DEFAULT_TEST_PAYMENT_METHOD, and the LIVE
    # lane FORWARDS it to Stripe as `payment_method`, where Stripe rejects it.
    # The live lane does NOT refuse it locally — that guard refuses only an EMPTY
    # or TEST payment method, never an unrecognized prefix — so do not read
    # flag-OFF as locally fail-closed on the live lane. `pm_` and `vt_` are
    # untouched in BOTH flag states.
    acp_spt_capture_enabled: bool = (
        os.getenv("ACP_SPT_CAPTURE_ENABLED", "false").strip().lower()
        in {"true", "1", "on", "yes"}
    )

    # ---- Tier-2 native-handoff lane (mid-man routing, 2026-07-23) ----
    # Three-tier checkout routing: in-chat charge (pivota_psp) > NATIVE HANDOFF
    # (the transaction completes on the merchant's OWN checkout — platform_native
    # / delegated_token settlement rails from PR #1576) > redirect floor. Default
    # OFF: with the flag off the lane decision is byte-identical to the two-tier
    # charge-or-redirect behavior. Flag ON only changes merchants who would have
    # hit the redirect floor anyway — the charge lane always outranks it.
    tier2_native_handoff_enabled: bool = (
        os.getenv("TIER2_NATIVE_HANDOFF_ENABLED", "false").strip().lower() == "true"
    )
    # Staged-rollout allowlist mirroring the charge canary's convention: when
    # non-empty, only listed merchants route to the native handoff (the global
    # flag alone would move every rail-bearing merchant at once). Empty = no
    # narrowing once the flag is on.
    tier2_native_handoff_merchants_raw: str = os.getenv(
        "TIER2_NATIVE_HANDOFF_MERCHANTS", ""
    )

    @property
    def tier2_native_handoff_merchants(self) -> frozenset:
        raw = (self.tier2_native_handoff_merchants_raw or "").strip()
        if not raw:
            return frozenset()
        return frozenset(m.strip() for m in raw.split(",") if m.strip())

    # ---- Warm-handoff click lane (Pivota_Warm_Handoff_Click_Lane_Spec_2026-07-22.md) ----
    # Upgrades the public GET /r attributed redirect from a cold brand link to a PRE-BUILT
    # cart on the brand's own Shopify checkout, by calling the PIVOTA-Agent gateway's
    # internal resolve endpoint at click time. Default OFF: flag off is byte-identical to
    # today's redirect. Any miss (unreachable brand / timeout / error) falls back to the
    # cold redirect — never a dead end. Cart-build only; never payment, never completion.
    outbound_warm_handoff_enabled: bool = (
        os.getenv("OUTBOUND_WARM_HANDOFF_ENABLED", "false").strip().lower() == "true"
    )
    outbound_warm_handoff_resolve_url: str = os.getenv(
        "OUTBOUND_WARM_HANDOFF_RESOLVE_URL",
        "https://gateway.pivota.cc/internal/ucp/warm-handoff/resolve",
    )
    # Shared secret for the gateway's internal endpoint (X-Internal-Key). Unset = the
    # click lane never attempts a warm handoff (fail-closed even with the flag on).
    outbound_warm_handoff_internal_key: Optional[str] = os.getenv(
        "OUTBOUND_WARM_HANDOFF_INTERNAL_KEY"
    )
    # Canary allowlist of brand domains (comma-separated, e.g. "cosrx.com,skin1004.com").
    # Non-empty allowlist = ONLY those brands are warm-eligible. Empty allowlist = the
    # percentage rollout below decides.
    outbound_warm_handoff_brands_raw: str = os.getenv("OUTBOUND_WARM_HANDOFF_BRANDS", "")

    @property
    def outbound_warm_handoff_brands(self) -> frozenset:
        raw = (self.outbound_warm_handoff_brands_raw or "").strip()
        if not raw:
            return frozenset()
        out = set()
        for b in raw.split(","):
            host = b.strip().lower().lstrip(".")
            if host.startswith("www."):
                host = host[4:]
            if host:
                out.add(host)
        return frozenset(out)

    # Percentage rollout (0-100) used ONLY when the brand allowlist is empty. Assignment
    # is a stable hash of the redirect token so prefetch + click land in the same bucket.
    outbound_warm_handoff_rollout_pct: int = int(
        os.getenv("OUTBOUND_WARM_HANDOFF_ROLLOUT_PCT", "0") or "0"
    )
    # FACT-DRIVEN ELIGIBILITY (default OFF). When on, a host OUTSIDE the brand allowlist is also
    # warm-eligible if its token was minted with `warm_fact: human_handoff`: offers.resolve asked
    # db.merchant_purchasability.human_handoff_allowed for that cold link's host and the buyer's
    # market and got a fresh yes. The stamp is written only while this flag is on and rides inside
    # the HMAC, so turning it on cannot falsify a `cart_prefilled: false` already sent, and turning
    # it off only narrows. See services/outbound_warm_handoff.WARM_FACT_KEY.
    outbound_warm_handoff_fact_eligible: bool = (
        os.getenv("OUTBOUND_WARM_HANDOFF_FACT_ELIGIBLE", "false").strip().lower() == "true"
    )
    # Hard ceiling on the gateway resolve call — a shopper is waiting on the 302.
    outbound_warm_handoff_timeout_seconds: float = float(
        os.getenv("OUTBOUND_WARM_HANDOFF_TIMEOUT_SECONDS", "2.5") or "2.5"
    )

    # ---- Deal lane (docs/adr/ADR-027-best-effective-price-from-checkout-verified-deals.md) ----
    # Checkout-verified deals: storage in db/deal_lane.py. Every flag is DEFAULT OFF and each stops its
    # own part alone. Nothing reads them yet. These are properties, not fields, so BaseSettings never
    # parses them: a value it would reject would otherwise fail Settings() at import and take down web
    # and every job. Only "true" (any case) turns a flag on; anything else is off. A limit that is not
    # an integer, or is outside its bounds, falls back to its default. Each is read from the env on
    # every access and has no setter: tests change one with monkeypatch.setenv, not setattr.
    # D7 kill switches. A stop row for a market acts as if the first three were off there.
    @property
    def deal_lane_emit_enabled(self) -> bool:
        return _deal_flag("DEAL_LANE_EMIT_ENABLED")

    @property
    def deal_lane_ranking_enabled(self) -> bool:
        return _deal_flag("DEAL_LANE_RANKING_ENABLED")

    # `/r` appends `discount=` (or, on the network lane, switches to the coded link).
    @property
    def deal_lane_discount_param_enabled(self) -> bool:
        return _deal_flag("DEAL_LANE_DISCOUNT_PARAM_ENABLED")

    @property
    def deal_verify_job_enabled(self) -> bool:
        return _deal_flag("DEAL_VERIFY_JOB_ENABLED")

    # D3 testing scope. Non-connected stores with no program relationship: off until Q2's separate
    # approval. Joined programs' feed codes: off until Q13's permission rows exist (Phase 2).
    @property
    def deal_verify_nonconnected_enabled(self) -> bool:
        return _deal_flag("DEAL_VERIFY_NONCONNECTED_ENABLED")

    @property
    def deal_verify_program_enabled(self) -> bool:
        return _deal_flag("DEAL_VERIFY_PROGRAM_ENABLED")

    # D3 hard limits: reference carts per host per UTC day (counted in deal_verify_host_daily_carts),
    # and the life of a verification, whose 24h is a ceiling, never a promise.
    @property
    def deal_verify_max_carts_per_host_per_day(self) -> int:
        return _deal_int("DEAL_VERIFY_MAX_CARTS_PER_HOST_PER_DAY", default=20, low=1, high=100)

    @property
    def deal_verify_ttl_hours(self) -> int:
        return _deal_int("DEAL_VERIFY_TTL_HOURS", default=24, low=1, high=24)

    # The crawled-code verifier (services/deal_code_verifier.py), a step at the end of each refresh run: at most this
    # many reference carts per run, over all hosts (one per host per run).
    @property
    def deal_verify_max_carts_per_run(self) -> int:
        return _deal_int("DEAL_VERIFY_MAX_CARTS_PER_RUN", default=10, low=1, high=200)

    # The gateway's internal verify route (gw#2552) and its X-Internal-Key. A key shorter than the route's own minimum
    # (43 characters) keeps the verifier off, as the route keeps itself dark with one. NO default URL: unset (or not
    # https) keeps the verifier off, so a staging job can never send its key to the prod gateway (review P3-9).
    # Prod: https://gateway.pivota.cc/internal/ucp/discount-code/verify.
    @property
    def deal_verify_route_url(self) -> str:
        return (os.getenv("DEAL_VERIFY_ROUTE_URL") or "").strip()

    @property
    def deal_verify_internal_key(self) -> str:
        return (os.getenv("DEAL_VERIFY_INTERNAL_KEY") or "").strip()

    # Shadow capture of merchant-published codes from store pages the refresh already downloads
    # (services/deal_code_capture.py): counts and logs, writes nothing. Set on the refresh job only.
    @property
    def deal_code_capture_shadow(self) -> bool:
        return _deal_flag("DEAL_CODE_CAPTURE_SHADOW")

    # Record what the shadow capture finds in observed_store_offers (services/deal_code_capture_writer.py), as
    # unverified merchant_published rows. Only acts while DEAL_CODE_CAPTURE_SHADOW is on too (capture runs only
    # then). Writing is storage, not testing: nothing is verified or served from it.
    @property
    def deal_code_capture_write(self) -> bool:
        return _deal_flag("DEAL_CODE_CAPTURE_WRITE")

    # ---- Affiliate sub-ID on the `/r` click-out (ADR-025 D2; services/affiliate_subid.py) ----
    # `/r` writes our click id into the affiliate network's sub-ID parameter on a
    # destination whose host is a mapped network, so a network commission report can be joined back
    # to the click. DEFAULT OFF: off, `/r` is byte-identical to before. Read from the env on every
    # access (a property, like the deal-lane flags): tests use monkeypatch.setenv, not setattr.
    @property
    def affiliate_subid_click_id_enabled(self) -> bool:
        return _deal_flag("AFFILIATE_SUBID_CLICK_ID_ENABLED")

    # Optional JSON object {"<host suffix>": "<param name>" | {"param": ..., "form": "hex"|"clk"} | null}
    # merged over the code's map, so ops can add (or, with null, remove) a network without a deploy.
    # Parsed and validated in services/affiliate_subid.subid_param_map; anything malformed, or a
    # parameter that carries the destination or an id (SUBID_PARAM_DENYLIST), is ignored, never raised.
    @property
    def affiliate_subid_params_json(self) -> str:
        return os.getenv("AFFILIATE_SUBID_PARAMS_JSON") or ""

    # ---- Capability-based checkout gate (Fix Plan A, option (ii)) ----
    # Lets a protocol-capable merchant (a row in pcs_merchant_capabilities) create an
    # order WITHOUT a merchant_psps row — for the protocol/deferred-payment lane only.
    # Default OFF (fail-closed): with the flag off, order-create keeps its exact
    # today's behavior (a missing PSP is still a hard 400). Same-named flag as the
    # PIVOTA-Agent serving gate (AGENT_CHECKOUT_CAPABILITY_GATE). This flag ONLY
    # relaxes the order-CREATE PSP requirement on the deferred-payment path; it does
    # NOT authorize a synchronous charge against a non-PSP merchant (see the mapped
    # charge-path seam in the runbook).
    agent_checkout_capability_gate: bool = (
        os.getenv("AGENT_CHECKOUT_CAPABILITY_GATE", "false").strip().lower()
        in {"true", "1", "on", "yes"}
    )
    # Canary scope: comma-separated merchant ids. When NON-EMPTY, the capability-gate
    # bypass applies ONLY to a merchant on this list (so the first flip opens exactly
    # one pilot merchant, never everyone). EMPTY (default) = no per-merchant
    # restriction (the boolean flag governs globally). Never widens on its own.
    agent_checkout_capability_gate_merchants: frozenset[str] = frozenset(
        m.strip()
        for m in os.getenv("AGENT_CHECKOUT_CAPABILITY_GATE_MERCHANTS", "").split(",")
        if m.strip()
    )

    # Readiness audit / thin-slice flags
    feature_readiness_audit: bool = os.getenv("FEATURE_READINESS_AUDIT", "false").lower() == "true"
    feature_readiness_ucp_thin_slice: bool = os.getenv("FEATURE_READINESS_UCP_THIN_SLICE", "false").lower() == "true"
    feature_readiness_real_merchant_alpha: bool = os.getenv("FEATURE_READINESS_REAL_MERCHANT_ALPHA", "false").lower() == "true"
    feature_readiness_source_of_truth_v1: bool = os.getenv("FEATURE_READINESS_SOURCE_OF_TRUTH_V1", "false").lower() == "true"
    feature_readiness_canonical_checkout_alpha: bool = os.getenv("FEATURE_READINESS_CANONICAL_CHECKOUT_ALPHA", "false").lower() == "true"
    readiness_alpha_merchant_id: Optional[str] = os.getenv("READINESS_ALPHA_MERCHANT_ID")
    readiness_internal_api_key: Optional[str] = os.getenv("READINESS_INTERNAL_API_KEY")
    readiness_allow_unauthenticated_dev: bool = os.getenv("READINESS_ALLOW_UNAUTHED_DEV", "false").lower() == "true"
    
    # Amazon SP-API Integration
    amazon_sp_api_client_id: Optional[str] = os.getenv("AMAZON_SP_API_CLIENT_ID")
    amazon_sp_api_client_secret: Optional[str] = os.getenv("AMAZON_SP_API_CLIENT_SECRET")
    amazon_sp_api_region: str = os.getenv("AMAZON_SP_API_REGION", "na")  # na, eu, fe
    enable_amazon_sp_api: bool = os.getenv("FEATURE_AMAZON_SP_API", "false").lower() == "true"
    
    # Email / notifications
    sendgrid_api_key: Optional[str] = os.getenv("SENDGRID_API_KEY")
    smtp2go_api_key: Optional[str] = os.getenv("SMTP2GO_API_KEY")
    smtp2go_email_api_key: Optional[str] = os.getenv("SMTP2GO_EMAIL_API_KEY")
    from_email: str = os.getenv("FROM_EMAIL", "noreply@pivota.ai")
    support_email: str = os.getenv("SUPPORT_EMAIL", "support@pivota.ai")
    # Merchant Portal base URL (used for password reset links)
    merchant_portal_base_url: str = os.getenv("MERCHANT_PORTAL_BASE_URL", "https://merchant.pivota.cc")
    # Merchant signup URL used by partner invite links.
    merchant_signup_base_url: str = os.getenv("MERCHANT_SIGNUP_BASE_URL", "https://merchant.pivota.cc/signup")
    # Employee Portal base URL (used for password reset links for employee accounts)
    employee_portal_base_url: str = os.getenv("EMPLOYEE_PORTAL_BASE_URL", "https://employee.pivota.cc")
    # Agent/Developer Portal base URL (used for password reset links)
    # Note: developer portal is the canonical hostname (e.g., https://developer.pivota.cc)
    agent_portal_base_url: str = os.getenv("AGENT_PORTAL_BASE_URL", "https://developer.pivota.cc")
    # Canonical public backend/API hostname for developer-facing contracts.
    public_api_base_url: str = os.getenv("PUBLIC_API_BASE_URL", "")
    
    # AP2 Protocol (Phase 4++)
    enable_ap2_routes: bool = os.getenv("ENABLE_AP2_ROUTES", "false").lower() == "true"
    admin_api_token: Optional[str] = os.getenv("ADMIN_API_TOKEN")  # Admin authentication token
    platform_signing_key: Optional[str] = os.getenv("PLATFORM_SIGNING_KEY")  # For receipt signing
    
    # JWT
    # The default is a REPO LITERAL: anyone who can read this file can forge a
    # token for any role if JWT_SECRET_KEY is unset. That is why
    # _enforce_jwt_secret_strength() at the bottom of this module refuses to let
    # the process boot on a real server while this default (or any secret under
    # JWT_SECRET_MIN_LENGTH bytes) is in effect.
    jwt_secret_key: str = os.getenv("JWT_SECRET_KEY", DEFAULT_JWT_SECRET_KEY)
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 60 * 24  # 24 hours
    
    # Supabase
    supabase_url: Optional[str] = os.getenv("SUPABASE_URL")
    supabase_anon_key: Optional[str] = os.getenv("SUPABASE_ANON_KEY")
    supabase_service_role_key: Optional[str] = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    
    # CORS
    dev_mode: bool = os.getenv("DEV_MODE", "false").lower() == "true"
    # Additional CORS settings
    cors_allow_credentials: bool = os.getenv("CORS_ALLOW_CREDENTIALS", "true").lower() == "true"
    cors_expose_headers: list = ["X-Request-Id", "X-Total-Count"]

    # Agent catalog quality thresholds (for gating/boosting in Agent product APIs)
    cq_min_for_agent: float = float(os.getenv("CQ_MIN_FOR_AGENT", "0"))
    mr_min_for_agent: float = float(os.getenv("MR_MIN_FOR_AGENT", "0"))

    # Agent ranking weights (search / find_products)
    ranking_w_rel: float = float(os.getenv("AGENT_RANK_W_REL", "0.6"))
    ranking_w_quality: float = float(os.getenv("AGENT_RANK_W_QUALITY", "0.2"))
    ranking_w_enrichment: float = float(os.getenv("AGENT_RANK_W_ENRICHMENT", "0.2"))
    ranking_w_business: float = float(os.getenv("AGENT_RANK_W_BUSINESS", "0.0"))

    # Phase C — multi-market audit support (scaffolding).
    # When the flag is OFF (default), audits run single-market against
    # audit_default_market_locale. When ON, audits also run probes
    # for each market in phase_c_enabled_markets and surface per-
    # market scores in merchant_view.receipts.markets + a
    # "Localize for market X" action when gap > threshold.
    #
    # DO NOT enable in production until:
    #   1. Concurrency caps from #384 are confirmed stable under
    #      multi-market load (caps multiply: 3 markets × 5 products
    #      × 3 probes = 45 probes per audit, bounded by per-merchant
    #      semaphore)
    #   2. Staging load test confirms upstream LLM provider doesn't
    #      hit quota (per feedback_llm_call_multipliers.md)
    audit_default_market_locale: str = os.getenv(
        "AUDIT_DEFAULT_MARKET_LOCALE", "en-US",
    )
    phase_c_multi_market_enabled: bool = (
        os.getenv("PHASE_C_MULTI_MARKET_ENABLED", "false").lower() == "true"
    )
    # Comma-separated locale list, e.g. "en-US,en-GB,ja-JP". Default
    # mirrors single-market behavior so flipping the enable flag with
    # an unset list doesn't accidentally fire a 3-locale audit.
    phase_c_enabled_markets_raw: str = os.getenv(
        "PHASE_C_ENABLED_MARKETS", "en-US",
    )

    @property
    def phase_c_enabled_markets(self) -> list:
        return [
            m.strip()
            for m in (self.phase_c_enabled_markets_raw or "").split(",")
            if m.strip()
        ]

    # BD cold-start audit — catalog-intelligence integration.
    # The Pivota-catalog-intelligence service (separate repo, Express +
    # Puppeteer) does the heavy lifting for product discovery against
    # cold-target brand sites. When configured, the cold-start endpoint
    # calls it as the primary discovery path; falls back to in-process
    # brand_product_discovery when unreachable / not configured.
    catalog_intelligence_base_url: str = os.getenv(
        "CATALOG_INTELLIGENCE_BASE_URL", "",
    )
    catalog_intelligence_api_key: str = os.getenv(
        "CATALOG_INTELLIGENCE_API_KEY", "",
    )
    # Puppeteer extraction can take 30-90s for large catalogs; this is
    # a hard ceiling, not a target. Discovery is best-effort — if it
    # exceeds this, we fall back to lightweight regex discovery.
    catalog_intelligence_timeout_s: float = float(
        os.getenv("CATALOG_INTELLIGENCE_TIMEOUT_S", "90"),
    )

    # LLM probe concurrency caps (Phase C prerequisite).
    # Per feedback_llm_call_multipliers.md: PR #278 took backend down
    # when uncapped concurrent probes saturated the upstream LLM
    # provider. Phase C multi-market would multiply this 3-6x; both
    # caps must be in place before that lands.
    #   - global: total in-flight LLM probes across all merchants;
    #     caps the backend's overall LLM-provider load.
    #   - per_merchant: in-flight probes for a single merchant_id;
    #     prevents one merchant's audit from starving others.
    # Defaults sized for current single-market traffic. Phase C's
    # multi-market work should re-tune AFTER staging load test.
    llm_probe_global_max_concurrent: int = int(
        os.getenv("LLM_PROBE_GLOBAL_MAX_CONCURRENT", "30")
    )
    llm_probe_per_merchant_max_concurrent: int = int(
        os.getenv("LLM_PROBE_PER_MERCHANT_MAX_CONCURRENT", "5")
    )

    # Phase D wire-up: GSC OAuth + Indexing API + URL Inspection API.
    # Feature flag: stays OFF until creds are configured + a smoke
    # test confirms the OAuth callback round-trips. Once flipped on,
    # the audit's "Grant GSC access" CTA links into the OAuth flow
    # and the audit pipeline starts consuming gsc_url_submissions
    # state.
    gsc_integration_enabled: bool = (
        os.getenv("GSC_INTEGRATION_ENABLED", "false").lower() == "true"
    )
    google_oauth_client_id: str = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "")
    google_oauth_client_secret: str = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "")
    google_oauth_redirect_uri: str = os.getenv(
        "GOOGLE_OAUTH_REDIRECT_URI",
        # This exact string is ALSO registered in the Google Cloud console as an authorized
        # redirect URI; Google rejects the flow on any mismatch. Production overrides it via env,
        # so changing the default here is inert until BOTH the console entry and the env var move
        # (see R4 in the migration audit) — do those together, registering the new URI alongside
        # the old one before removing either.
        "https://api.pivota.cc/api/gsc/oauth/callback",
    )

    # ADR-006: Pivota-owned GSC indexing. Distinct principal from the
    # per-merchant OAuth flow above — a single Pivota-owned service
    # account that is the *verified owner* of the canonical PDP property
    # (agent.pivota.cc), so Pivota can submit its OWN canonical URLs to
    # the Indexing API. Flag is separate from gsc_integration_enabled so
    # the two principals flip independently (ADR-006 open-question #2).
    # Stays OFF until the Phase-1 validation spike proves Google honors
    # product-URL submissions under the Pivota credential.
    gsc_pivota_submit_enabled: bool = (
        os.getenv("GSC_PIVOTA_SUBMIT_ENABLED", "false").lower() == "true"
    )
    # Raw service-account credentials JSON (the file Google hands you for
    # a service account), passed as an env string. Empty = not configured.
    gsc_pivota_service_account_json: str = os.getenv(
        "GSC_PIVOTA_SERVICE_ACCOUNT_JSON", ""
    )
    # The verified Search Console property for the canonical PDPs, used as
    # `siteUrl` for URL Inspection read-back (e.g. "https://agent.pivota.cc/").
    gsc_pivota_property_url: str = os.getenv("GSC_PIVOTA_PROPERTY_URL", "")

    # Master kill-switch for the audit executor-agent dispatch layer (content
    # brief, canonical-PDP enrichment, competitor insights, GSC submission,
    # sitemap freshness). Default ON = current behavior. Set to false to
    # globally disable all post-audit agent side-effects (Gemini spend, Google
    # API calls, merchant_tasks creation) in one place, e.g. during an incident
    # or before a merchant-consent model ships. Per-agent flags (GSC, Gemini
    # key) still apply on top of this.
    audit_executor_dispatch_enabled: bool = (
        os.getenv("AUDIT_EXECUTOR_DISPATCH_ENABLED", "true").lower() == "true"
    )

    # IndexNow: notify Bing (which powers ChatGPT search), Yandex, and other
    # participating engines that a canonical PDP became newly citable so it gets
    # crawled. Unlike the GSC Indexing API above (gated off pending proof Google
    # honors product URLs), IndexNow IS honored for ordinary content pages, so
    # this is our live discovery trigger. Best-effort. OFF by default (mirrors the
    # GSC flags — an external call shouldn't fire from tests/local); set
    # INDEXNOW_ENABLED=true in prod to activate ongoing auto-submit. The key
    # default matches the public key file hosted at https://{host}/{key}.txt.
    indexnow_enabled: bool = (
        os.getenv("INDEXNOW_ENABLED", "false").lower() == "true"
    )
    indexnow_host: str = os.getenv("INDEXNOW_HOST", "agent.pivota.cc")
    indexnow_key: str = os.getenv(
        "INDEXNOW_KEY", "a4951ce31e0fa749463bc9d0cfe0f352"
    )
    indexnow_endpoint: str = os.getenv(
        "INDEXNOW_ENDPOINT", "https://api.indexnow.org/indexnow"
    )

    @property
    def cors_origins(self) -> list:
        """Parse comma-separated origins from environment variable"""
        origins_str = os.getenv("ALLOWED_ORIGINS", "")
        if origins_str:
            return [origin.strip() for origin in origins_str.split(",") if origin.strip()]
        return []
    
    class Config:
        env_file = ".env"

# Global settings instance
settings = Settings()


_jwt_secret_verified = False


def require_jwt_secret() -> str:
    """Return the signing secret, refusing on a real server if it is forgeable.

    THE TRIGGER IS USE, NOT IMPORT, and that distinction is the whole point.
    This check first ran at the bottom of this module, so merely importing
    `config.settings` enforced it — and `db/database.py` imports it, so every
    Cloud Run JOB inherited it. Jobs carry CLOUD_RUN_JOB/CLOUD_RUN_EXECUTION and
    set PIVOTA_ENV=production, so both platform predicates fire; none of the 19
    jobs in pivota-prod mounts JWT_SECRET_KEY, and none of them verifies a
    token. Nine of the eleven Python job entrypoints died at import on a check
    for a secret they never use — silently, since a cron job that stops running
    pages nobody.

    Import-time enforcement in utils/auth.py would not have fixed it either:
    jobs/external_referral_refresh.py loads that module transitively. The only
    boundary that separates "issues or verifies tokens" from "runs a batch job"
    is reading the secret, so that is where the check lives.

    Verified once per process. A failure does not latch, so it raises on every
    subsequent attempt rather than passing the second time.
    """
    global _jwt_secret_verified
    if not _jwt_secret_verified:
        _enforce_jwt_secret_strength(settings)
        _jwt_secret_verified = True
    return settings.jwt_secret_key


def reset_jwt_secret_verification() -> None:
    """Forget that this process already verified the secret.

    A test seam, mirroring config.platform.reset_platform_state(). Without it
    the memo latches for the life of a pytest worker, so any future IN-PROCESS
    test of the guard would silently depend on whether something else had
    already tripped it. The suite currently sidesteps this with subprocesses;
    this is so the next person does not have to.
    """
    global _jwt_secret_verified
    _jwt_secret_verified = False


def _enforce_jwt_secret_strength(current: "Settings") -> None:
    """Refuse to run on a real server with a forgeable JWT secret.

    A deleted config/production.py used to declare `Field(...,
    env="JWT_SECRET_KEY", min_length=32)`, which read like this was already
    enforced. It never was: nothing instantiated that ProductionSettings, and
    the module could not even be imported under Pydantic v2. The secret that
    actually signs tokens is the one bound here and read by utils/auth.py, and
    it had no length check at all until this guard.

    BOTH platform conjuncts, deliberately: is_deployed() and is_production() are
    independent. is_production() alone would exempt every staging revision;
    is_deployed() alone would exempt a PIVOTA_ENV=production host that injects
    no platform markers. A weak signing key is unacceptable on either.
    """
    secret = current.jwt_secret_key or ""
    if secret == DEFAULT_JWT_SECRET_KEY:
        problem = (
            "JWT_SECRET_KEY is unset, so the signing key is the default literal "
            "committed in config/settings.py — every token is forgeable from a "
            "checkout of this repo"
        )
    elif len(secret.encode("utf-8")) < JWT_SECRET_MIN_LENGTH:
        problem = (
            f"JWT_SECRET_KEY is {len(secret.encode('utf-8'))} bytes; HS256 "
            f"requires at least {JWT_SECRET_MIN_LENGTH} (RFC 7518 §3.2)"
        )
    else:
        return

    if is_deployed() or is_production():
        raise RuntimeError(
            f"Refusing to sign or verify tokens: {problem}. "
            f"Set JWT_SECRET_KEY to at least {JWT_SECRET_MIN_LENGTH} bytes of "
            "random data on this revision "
            "(e.g. `python -c 'import secrets;print(secrets.token_urlsafe(48))'`)."
        )

    # Local/dev/test: allowed, so the suite runs without secrets — but say so,
    # because the same weak key silently signs real-looking tokens here too.
    logger.warning(
        "JWT secret is weak (%s). Permitted only because this host is not "
        "deployed and not production.", problem,
    )
