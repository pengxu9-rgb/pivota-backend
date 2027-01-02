"""scripts/ops/reap_staging_preflight.py: its registry lists every table and column this repo can create, and
its census and scrub work on SQLite. A NEW TABLE OR COLUMN FAILS HERE until it has a registry line.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import importlib
import importlib.util
import pkgutil
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.sandbox_test_addresses import STAGING_DB_IP

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ops" / "reap_staging_preflight.py"
PACKER = REPO / "scripts" / "ops" / "pack_inline_program.py"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


P = _load(SCRIPT, "reap_staging_preflight_registry_under_test")
BUYER = "BUYERSECRET"

# --- the registry lists what the repo can create --------------------------------------------------

#: Views the migrations define: they hold no data of their own and the tool does not list them.
_VIEWS = {"order_refund_summary", "psp_data_quality", "psp_usage_stats", "routing_conflict_summary",
          "agent_revenue_summary", "product_relationship_edges"}


#: Printed by every failure below: what to change, and where.
HOW_TO = """
HOW TO FIX, one line in scripts/ops/reap_staging_preflight.py, the block named _REGISTRY_TEXT (sorted by table):

    a new table:    my_table: id merchant_id status created_at
    a new column:   add its name to the end of its table's line

Can the column hold a buyer's data? Then put a mark right after its name, and add `table.col=mark` to MARKS in
tests/test_reap_staging_preflight_registry.py:
    =c contact   =k card   =l link   =f fingerprint or reference   =t password or token   =p personal
    =x JSON or free text that can hold any of those
    !  instead of =  when the row must never change; then also give the table a reason in HOLD_REASONS
A table with a queue (status plus attempts, a retry time or a claim) also needs a Work entry, or a line with a
reason in NOT_A_BUYER_QUEUE. Not sure about a mark? Mark it =x: a marked column is counted and cleared on staging.
A payment whose end may not be recorded needs a rule in ROW_HOLDS; a column naming another table's row, a Link.

A gateway table or column fails nothing here (this CI builds no gateway tables): add its line by hand when you add it
to the gateway, or the first census after a restore stops on it.

The full rules are in the comment above _REGISTRY_TEXT. Run just this check with:
    python -m pytest -q tests/test_reap_staging_preflight_registry.py -k registry_lists
"""


def _ready_lines(missing):
    """The lines to paste, for what is missing."""
    tables, columns = {}, {}
    for (table, column), origin in missing.items():
        (columns if table in P.REGISTRY else tables).setdefault(table, []).append((column, origin))
    out = []
    for table, found in sorted(tables.items()):
        out.append(f"ADD this line:     {table}: " + " ".join(c for c, _ in found) + f"      (from {found[0][1]})")
    for table, found in sorted(columns.items()):
        out.append(f"ADD to the line of {table}: " + " ".join(c for c, _ in found) + f"      (from {found[0][1]})")
    return "\n".join(out)


def _check(declared):
    missing = _missing(declared)
    assert not missing, "\n\n" + _ready_lines(missing) + "\n" + HOW_TO


#: db modules a test run cannot import, by name. Any OTHER import failure is a failure here: such a module's
#: tables would go unchecked.
_UNIMPORTABLE = frozenset()


@pytest.fixture(scope="module")
def metadata():
    import db  # noqa: F401

    failed = set()
    for mod in pkgutil.iter_modules([str(REPO / "db")]):
        if mod.name != "migrations":
            try:
                importlib.import_module(f"db.{mod.name}")
            except Exception:  # noqa: BLE001 — collected and compared below
                failed.add(mod.name)
    assert failed == _UNIMPORTABLE, failed
    from db.database import metadata as found

    return found


def _declared_by_source():
    """table -> {column: file} named by the CREATE TABLE and ADD COLUMN text in this repo's Python."""
    import test_repo_sql_prepare_postgres as gate

    declared = {}
    for path in sorted(REPO.rglob("*.py")):
        parts = path.relative_to(REPO).parts
        if parts[0] in ("tests", "node_modules") or any(p.startswith(".") or p == "venv" for p in parts):
            continue
        text = path.read_text(encoding="utf-8")
        if not re.search(r"(CREATE|ALTER)\s+(UNLOGGED\s+)?TABLE", text, re.I):
            continue
        origin = "/".join(parts)
        for node in ast.walk(ast.parse(text)):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            # Only SQL text: prose that mentions CREATE TABLE does not start with it.
            if re.match(r"\s*(--[^\n]*\n\s*)*(CREATE (UNLOGGED )?TABLE|ALTER TABLE)\b", node.value, re.I):
                body = gate._strip_sql_noise(node.value)
                found = []
                for match in gate._CREATE_TABLE_RE.finditer(body):
                    found.append((gate._bare_table(match.group(1)),
                                  gate._columns_declared_in_create(body, match.end() - 1)))
                for table, tail in gate._ADD_COLUMN_RE.findall(body):
                    found.append((gate._bare_table(table),
                                  {c.replace('"', "").lower() for c in gate._ADD_COLUMN_NAME_RE.findall(tail)}))
                for table, columns in found:
                    for column in sorted(columns):
                        declared.setdefault(table, {}).setdefault(column, origin)
    for noise in ("if", "only"):  # `ADD COLUMN IF NOT EXISTS` built from a format string
        declared.pop(noise, None)
        for columns in declared.values():
            columns.pop(noise, None)
    return declared


def _missing(declared):
    """{(table, column): where it is declared} the registry does not list."""
    return {
        (table, column): origin
        for table, columns in sorted(declared.items()) if table not in _VIEWS
        for column, origin in columns.items() if column not in P.REGISTRY.get(table, {})}


def test_the_registry_lists_every_model_table_and_column(metadata):
    declared = {t.name: {c.name: "a db/ model" for c in t.columns} for t in metadata.tables.values()}
    assert len(declared) > 120, len(declared)
    _check(declared)


def test_the_registry_lists_every_migration_table_and_column():
    import test_repo_sql_prepare_postgres as gate

    declared = {t: {c: "db/migrations" for c in sorted(columns)}
                for t, columns in gate._columns_declared_by_migrations().items()}
    assert len(declared) > 250, len(declared)
    _check(declared)


def test_the_registry_lists_every_table_the_code_creates_at_run_time():
    declared = _declared_by_source()
    assert {"a2a_rail_purchases", "agent_webhook_deliveries", "agent_purchases"} <= set(declared)
    _check(declared)


def test_the_drift_check_sees_a_new_table_and_column_and_prints_the_line_to_paste():
    with pytest.raises(AssertionError) as table:
        _check({"a_new_table": {"id": "db/migrations", "email": "db/migrations"}})
    said = str(table.value)
    assert "ADD this line:     a_new_table: id email      (from db/migrations)" in said
    with pytest.raises(AssertionError) as column:
        _check({"orders": {"order_id": "x", "buyer_phone": "routes/x.py"}})
    assert "ADD to the line of orders: buyer_phone      (from routes/x.py)" in str(column.value)
    for said in (said, str(column.value)):
        for part in ("scripts/ops/reap_staging_preflight.py", "_REGISTRY_TEXT", "MARKS", "HOLD_REASONS", "=c contact"):
            assert part in said
    # ... and the printed lines are what the registry reads.
    assert P.parse_registry("a_new_table: id email") == {"a_new_table": {"id": None, "email": None}}


# --- the marks ------------------------------------------------------------------------------------

#: Every mark, by name. The other mark tests read the registry, so a mark that is dropped there would simply not
#: be tested; this list is what notices.
MARKS = """
mcp_oauth_admission.bucket=f
mcp_open_discovery_clients.client_secret_hash=t mcp_open_discovery_clients.redirect_uris=la
mcp_open_discovery_clients.client_name=x mcp_open_discovery_quotas.bucket=f mcp_open_discovery_grants.account_ref=f
agenpaz_shipment_bindings.purchase_id!f agenpaz_shipment_bindings.rail_purchase_id!f agenpaz_shipment_bindings.external_digest!f agenpaz_shipment_bindings.manifest!x
agenpaz_shipment_events.purchase_id!f agenpaz_shipment_events.event_digest!f agenpaz_shipment_events.packages!x
agenpaz_tracking_outbox.purchase_id!f
a2a_rail_buyer_refs.agent_user_ref_hash=f
a2a_rail_held_order_finish_audit.evidence_reference!f
a2a_rail_held_wait_close_audit.evidence_reference!f
a2a_rail_manual_resolution_audit.evidence_reference!f a2a_rail_manual_resolution_audit.provider_reference!f
a2a_rail_purchases.agent_user_ref_hash=f a2a_rail_purchases.checkout_url=l a2a_rail_purchases.payment_method_id=k
a2a_rail_purchases.payment_token_id=k a2a_rail_purchases.buyer_action_url=l
a2a_rail_purchases.merchant_order_status_url=l a2a_rail_purchases.buyer_email=c
a2a_rail_purchases.shipping_address=c a2a_rail_purchases.card_network=k a2a_rail_purchases.card_last4=k
a2a_rail_purchases.card_method_id=k a2a_rail_purchases.card_options=k
acp_checkout_sessions.buyer=c acp_checkout_sessions.items=xa acp_checkout_sessions.fulfillment_address=c
acp_checkout_sessions.quote=x acp_checkout_sessions.metadata=x acp_checkout_sessions.completion=x
acp_delegate_allowances.reason=x
after_sales_cases.agent_user_ref=f after_sales_cases.buyer_ref=f after_sales_cases.resolution=x
after_sales_cases.reason_text=x after_sales_cases.line_items_json=xa after_sales_cases.label_url=l
after_sales_cases.audit_log=x
agent_card_auth_decisions.issuer_card_ref=k
agent_consents.metadata=x
agent_decision_events.agent_context=x
agent_integration_logs.error_message=x agent_integration_logs.request_data=x agent_integration_logs.response_data=x
agent_issued_cards.quote_snapshot=x agent_issued_cards.issuer_card_ref=k agent_issued_cards.reveal_handle=l
agent_product_events.session_id=f agent_product_events.query=x
agent_product_basket_proofs.basket_id!f agent_product_basket_proofs.presence_ref!f
agent_product_basket_stores.basket_id!f agent_product_basket_stores.idempotency_key!f agent_product_basket_stores.purchase_id!f
agent_product_basket_stores.limit_presence_ref!f
agent_product_baskets.agent_user_ref_hash!f agent_product_baskets.basket_id!f agent_product_baskets.client_reference!x
agent_product_baskets.data!x agent_product_baskets.display_hash!f agent_product_baskets.gateway_user_ref!f agent_product_baskets.line_set_digest!f
agent_product_selections.client_reference!x agent_product_selections.data!x agent_product_selections.display_hash!f
agent_product_selections.gateway_user_ref!f agent_product_selections.idempotency_key!f agent_product_selections.agent_user_ref_hash!f
agent_product_selections.product_url!l agent_product_selections.purchase_id!f agent_product_selections.selection_id!f
agent_purchase_consents.rail_purchase_id!f agent_purchase_consents.rail_buyer_ref!f
agent_purchase_events.payload=x
agent_purchases.agent_user_ref_hash=f agent_purchases.routing_plan=x
agent_ranking_log.query=x agent_ranking_log.features=x
agent_usage_logs.ip_address=c agent_usage_logs.user_agent=c agent_usage_logs.error_message=x
agent_webhook_deliveries.payload=x agent_webhook_deliveries.request_headers=x
agent_webhook_deliveries.response_body=x agent_webhook_deliveries.last_error=x
agent_webhook_managed_inbox_events.source_ip=c agent_webhook_managed_inbox_events.user_agent=c
agent_webhook_managed_inbox_events.request_headers=x agent_webhook_managed_inbox_events.payload=x
agent_webhook_managed_inbox_events.raw_body=x
amazon_feeds.submission_data=x amazon_feeds.submission_result=x amazon_feeds.related_orders=x
ap2_transactions.ap2_request=x ap2_transactions.ap2_response=x
api_call_events.request_params=x
audit_logs.user_email=c audit_logs.ip_address=c
aurora_account_experiment_logs.event_data=x
aurora_account_profiles.skin_type=p aurora_account_profiles.sensitivity=p aurora_account_profiles.barrier_status=p
aurora_account_profiles.goals=p aurora_account_profiles.region=p aurora_account_profiles.budget_tier=p
aurora_account_profiles.current_routine=x aurora_account_profiles.contraindications=x
aurora_account_profiles.last_analysis=x aurora_account_profiles.itinerary=x aurora_account_profiles.travel_plan=x
aurora_account_profiles.travel_plans=x aurora_account_profiles.safety_prompt_state=x
aurora_account_profiles.chat_context=x aurora_account_profiles.age_band=p aurora_account_profiles.pregnancy_status=p
aurora_account_profiles.pregnancy_due_date=p aurora_account_profiles.lactation_status=p
aurora_account_profiles.high_risk_medications=x
aurora_account_skin_logs.notes=x aurora_account_skin_logs.target_product=p aurora_account_skin_logs.sensation=p
aurora_activity_details.detail_json=x
aurora_activity_events.payload=x aurora_activity_events.deeplink=l
aurora_auth_challenges.email=c aurora_auth_challenges.code_hash=t
aurora_budget_preference_events.identity_key!f aurora_budget_preference_events.tier!p
aurora_dupe_kb.kb_key!x aurora_dupe_kb.original!x aurora_dupe_kb.source_meta!x
aurora_ingredient_plans.plan_json=x
aurora_ingredient_research_kb.query_norm=x aurora_ingredient_research_kb.ingredient_profile_json=x
aurora_product_intel_kb.kb_key!l aurora_product_intel_kb.analysis!x aurora_product_intel_kb.source_meta!x
aurora_reco_runs.request_context_json=x aurora_reco_runs.reco_json=x
aurora_routine_versions.label=x aurora_routine_versions.am_steps=x aurora_routine_versions.pm_steps=x
aurora_routine_versions.areas=x aurora_routine_versions.audit=x
aurora_skin_diagnosis_artifacts.artifact_json=x
aurora_skin_logs.notes=x aurora_skin_logs.target_product=p aurora_skin_logs.sensation=p
aurora_skin_shadow_verify_runs.input_hash=f aurora_skin_shadow_verify_runs.verdict_json=x
aurora_skin_shadow_verify_runs.meta_json=x
aurora_travel_context_kb.kb_key!p aurora_travel_context_kb.destination_norm!p
aurora_user_experiment_logs.event_data=x
aurora_user_profiles.skin_type=p aurora_user_profiles.sensitivity=p aurora_user_profiles.barrier_status=p
aurora_user_profiles.goals=p aurora_user_profiles.region=p aurora_user_profiles.budget_tier=p
aurora_user_profiles.current_routine=x aurora_user_profiles.contraindications=x aurora_user_profiles.last_analysis=x
aurora_user_profiles.itinerary=x aurora_user_profiles.travel_plan=x aurora_user_profiles.travel_plans=x
aurora_user_profiles.safety_prompt_state=x aurora_user_profiles.chat_context=x aurora_user_profiles.age_band=p
aurora_user_profiles.pregnancy_status=p aurora_user_profiles.pregnancy_due_date=p
aurora_user_profiles.lactation_status=p aurora_user_profiles.high_risk_medications=x
aurora_users.email=c aurora_users.password_salt=t aurora_users.password_hash=t aurora_users.password_params=x
auth_credentials.password_hash=t
auth_identities.email=c auth_identities.email_normalized=c auth_identities.full_name=c
auth_identity_events.email_normalized=c auth_identity_events.details=x
authorization_tokens.token_hash=t authorization_tokens.scope_json=x
buyer_addresses.recipient_name=c buyer_addresses.line1=c buyer_addresses.line2=c buyer_addresses.city=c
buyer_addresses.region=c buyer_addresses.postal_code=c buyer_addresses.country=c buyer_addresses.phone=c
buyer_agent_links.agent_scoped_buyer_ref=f
buyer_audit_logs.details=x buyer_audit_logs.ip_address=c buyer_audit_logs.user_agent=c
buyer_identity_links.agent_user_ref_hash=f
buyer_ref_aliases.source_ref=f buyer_ref_aliases.target_ref=f
buyer_review_idempotency_keys.idempotency_key_hash!f buyer_review_idempotency_keys.request_hash!f
buyer_save_challenges.checkout_token_hash=t buyer_save_challenges.client_nonce_hash=t
card_rail_outcomes.failure_reason_raw=xs
catalog_quote_snapshots.quote_payload_json=x
catalog_sync_events.payload_json=x catalog_sync_events.error_message=x
checkout_decisions.quote_context=x checkout_decisions.psp_context=x
checkout_intents.buyer_ref=f checkout_intents.agent_user_ref=f checkout_intents.prefill=c
checkout_intents.checkout_token_hash=t
checkout_sessions.buyer=c checkout_sessions.items=xa checkout_sessions.fulfillment_address=c
checkout_sessions.quote=x checkout_sessions.payment_token=k checkout_sessions.order_permalink_url=l
citation_read_log.query=x citation_read_log.intent=x citation_read_log.client_ip=c
commerce_attribution_edges.metadata=x
commerce_interaction_events.session_id=f commerce_interaction_events.visitor_id=f
commerce_interaction_events.payload=x
commerce_interactions.session_id=f commerce_interactions.visitor_id=f commerce_interactions.metadata=x
commerce_kv.k!f commerce_kv.v!x
consent_audit_logs.details=x
delegate_tokens.payment_method=k delegate_tokens.billing_address=c delegate_tokens.risk_signals=x
delegate_tokens.metadata=x
dispute_records.reason=x dispute_records.raw_payload=x
employee_audit_logs.reason!x employee_audit_logs.before_json!x employee_audit_logs.after_json!x
employee_shopify_orders.name=x employee_shopify_orders.line_items=xa
external_identities.external_user_id=f external_identities.author_fingerprint=f external_identities.display_name=c
external_offers_cache.canonical_url=l external_offers_cache.payload_json=x
funnel_events.attribution_jsonb!x
gateway_caller_limit_counters.caller_key!f
idempotency_keys.request_body_hash!f idempotency_keys.response_body!x idempotency_keys.response_headers!x
import_batches.reviews_file_path=l import_batches.media_zip_path=l import_batches.report_json=x
import_items.external_review_id=f import_items.external_user_id=f import_items.payload_json=x
import_items.error_reason=x
layer1_bundle_samples_us.bundle_json=x
layer1_face_profile_samples_us.face_profile_json=x
layer1_similarity_report_samples_us.similarity_report_json=x
look_replicator_jobs.share_id=l look_replicator_jobs.reference_image_url=l look_replicator_jobs.selfie_image_url=l
look_replicator_jobs.undertone=p look_replicator_jobs.result_json=x look_replicator_jobs.error_message=x
look_replicator_jobs.tryon_image_url=l
look_replicator_users.email=c look_replicator_users.password_hash=t
mandates.constraints_json=x
media_assets.url=l media_assets.file_path=l
merchant_order_sync_jobs.payload=x merchant_order_sync_jobs.last_error=x
merchant_webhook_deliveries.payload=x merchant_webhook_deliveries.request_headers=x
merchant_webhook_deliveries.response_body=x merchant_webhook_deliveries.last_error=x
missing_catalog_products.normalized_query=x missing_catalog_products.query_sample=x missing_catalog_products.hints=x
missing_catalog_products.last_session_id=f missing_catalog_products.candidate_title=x
missing_catalog_products.candidate_url=l
mvp_events.geo_json!x mvp_events.payload_json!x mvp_events.payload_sha256!f
mvp_idempotency_keys.idem_key!f mvp_idempotency_keys.value_json!x
mvp_recommendation_packs.pack_json=x
offer_checkout_bindings.action_id!f offer_checkout_bindings.owner_hash!f offer_checkout_bindings.rail_purchase_id!f
offer_checkout_bindings.request_id!f offer_checkout_bindings.route_decision!x offer_checkout_bindings.snapshot_id!f
offer_intents.decision_id!f offer_intents.owner_hash!f offer_intents.request_id!f
offer_observations.action_id!f offer_observations.choice_action_id!f offer_observations.owner_hash!f
offer_observations.prior_action_id!f offer_observations.request_id!f
offer_payment_adjustments.rail_purchase_id!f offer_payment_adjustments.receipt_key!f
offer_payment_facts.rail_purchase_id!f offer_payment_facts.receipt_key!f offer_payment_facts.submission_key!f
order_events.error_message=x order_events.metadata=x
orders.customer_name=c orders.customer_email=c orders.shipping_address=c orders.items=xa orders.payment_method_id=k
orders.client_secret=k orders.tracking_number=l orders.agent_session_id=f orders.metadata=x orders.agent_user_ref=f
orders.agent_scoped_buyer_ref=f orders.tracking_url=l
outbound_click_events.session_id=f outbound_click_events.destination_url=l outbound_click_events.context=x
outbound_click_events.user_agent=c outbound_click_events.ip=c
outcome_samples_jp.sample_json=x
outcome_samples_us.sample_json=x
password_reset_tokens.user_email=c
payment_attempts.error_message=x payment_attempts.metadata=x
payments.metadata=x
pcs_audit_logs.payload_json!x pcs_audit_logs.payload_sha256!f
pcs_evidence_packs.manifest_json!x pcs_evidence_packs.assets_json!x
pcs_order_facts.payload_json!x pcs_order_facts.payload_sha256!f
pcs_orders_current.current_state_json=x
pcs_shopify_webhook_events.payload_json=x pcs_shopify_webhook_events.payload_sha256!f
photo_uploads.qc_advice=x photo_uploads.qc_details=x photo_uploads.object_key=l
platform_import_reports.original_filename=x platform_import_reports.raw_content=x platform_import_reports.s3_key=l
platform_orders.data=x platform_orders.shipment_data=x
product_reviews.title=x product_reviews.body=x product_reviews.body_redacted=x product_reviews.redaction=x
product_reviews.editor_note=x product_reviews.risk_flags=x
protocol_events.payload=x protocol_events.response=x protocol_events.error_details=x
public_order_lookup_logs.ip_address=c public_order_lookup_logs.email_normalized=c
quotes.request_fingerprint=f quotes.request_json=x quotes.snapshot_json=x quotes.quote_hash_sha256=f quotes.notes=x
readiness_checkout_sessions.continue_url=l readiness_checkout_sessions.session_payload=x
readiness_order_sync_events.event_payload=x
reap_agentic_enrollments.card_network=k reap_agentic_enrollments.card_last4=k reap_agentic_enrollments.hosted_url=l
reap_agentic_purchase_keys.agent_user_ref_hash!f reap_agentic_purchase_keys.idempotency_key!f
reap_agentic_purchase_keys.request_hash!f
reap_agentic_purchases.agent_user_ref_hash=f reap_agentic_purchases.return_url=l reap_agentic_purchases.hosted_url=l
reap_agentic_purchases.shipping_address=c reap_agentic_purchases.buyer_email=c reap_agentic_purchases.cart_url=ls
reap_checkout_dispatch_events.dispatch_key!f
reap_checkout_dispatch_resolution_audit.dispatch_key!f reap_checkout_dispatch_resolution_audit.evidence_reference!f
reap_checkout_manual_resolution_audit.evidence_reference!f
reap_unopened_attempt_retirements.agent_user_ref_hash!f reap_unopened_attempt_retirements.native_key!f
reap_unopened_attempt_retirements.cart_key!f reap_unopened_attempt_retirements.native_request_hash!f
reap_unopened_attempt_retirements.cart_request_hash!f
reap_webhook_events.card_id=k
reco_employee_feedback_events.session_id=f
reco_label_suggestions.rationale_user_visible=x reco_label_suggestions.input_hash=f reco_label_suggestions.session_id=f reco_label_suggestions.snapshot=x
refund_records.reason=x refund_records.raw_payload=x refund_records.error_message=x
refund_retry_queue.last_error=x
return_records.items_json=xa return_records.raw_payload=x
review_group_membership.evidence=x
reviews_invitation_send_jobs.last_error=x
reviews_invitation_shortlinks.code=l reviews_invitation_shortlinks.invitation_token=l
saved_card_reviews.card_handle!k saved_card_reviews.facts_digest!f saved_card_reviews.offer_digest!f saved_card_reviews.owner_hash!f
saved_card_reviews.purchase_id!f saved_card_reviews.rail_purchase_id!f saved_card_reviews.review_id!f saved_card_reviews.session_hash!f
seller_feedback.order_ref=f seller_feedback.dims_json=x seller_feedback.body=x
service_booking_notifications_outbox.payload=x service_booking_notifications_outbox.last_error=x
service_booking_notifications_outbox.metadata=x
service_bookings.alternate_slots=p service_bookings.deposit_payment_intent=k service_bookings.contact_email=c
service_bookings.contact_phone=c service_bookings.notes=x service_bookings.metadata=x
shop_account_claims.shop_sub_hash!f
shop_account_links.shop_sub_hash=fh shop_account_links.claimed_sub_hash=f shop_account_links.refresh_token_ct=t
shop_browse_history_events.image_url=l
shop_checkouts.shown_totals=x shop_checkouts.mandate_hash=fh shop_checkouts.order_ref_hash=fh
shop_pay_purchases.agent_user_ref_hash=f shop_pay_purchases.checkout_url=l shop_pay_purchases.store_checkout_id=l
shop_pay_purchases.pay_instrument_label=k shop_pay_purchases.buyer_action_url=l
shop_pay_purchases.merchant_order_status_url=l shop_pay_purchases.buyer_token_ciphertext=t
shop_link_attempts.state_hash=t shop_link_attempts.code_verifier_ct=t shop_link_attempts.nonce_hash=t
shop_login_otps.email_normalized=c shop_login_otps.phone=c shop_login_otps.otp_code=f shop_login_otps.ip_address=c
shop_user_passwords.password_hash=t
shop_users.email=c shop_users.email_normalized=c shop_users.phone=c
shopify_gdpr_requests.shopify_request=x shopify_gdpr_requests.resolution=x
shopify_order_poc_log.request_hash=f shopify_order_poc_log.buyer_email=c shopify_order_poc_log.shopify_order_name=x
shopify_order_poc_log.shopify_order_url=l shopify_order_poc_log.raw_order=x
shopping_briefs.raw_intent=x shopping_briefs.brief_json=x
stripe_events.payload_jsonb=x stripe_events.error=x
surface_click_events.session_id=f surface_click_events.destination_url=l surface_click_events.user_agent=c
surface_click_events.ip=c surface_click_events.context=x
transactions.meta=x
ugc_question_replies.body=x ugc_question_replies.risk_flags=x
ugc_questions.question=x ugc_questions.risk_flags=x
users.email=c users.password_hash=t users.full_name=c
vic_authorizations.authorization_id!f vic_authorizations.authorization_ref!f vic_authorizations.card_ref!f
vic_authorizations.consent_digest!f vic_authorizations.owner_hash!f
vic_operations.authorization_id!f vic_operations.challenge_ref!f vic_operations.credential_ref!f vic_operations.facts_digest!f
vic_operations.operation_id!f vic_operations.purchase_id!f vic_operations.rail_purchase_id!f vic_operations.review_id!f
vic_provider_journal.authorization_id!f vic_provider_journal.challenge_alias!f vic_provider_journal.challenge_cipher!l
vic_provider_journal.credential_alias!f vic_provider_journal.grant_alias!f vic_provider_journal.member_id!f
vic_provider_journal.method_id!f vic_provider_journal.operation_id!f vic_provider_journal.reference!f
vic_provider_journal.root_token_id!f vic_provider_journal.token_id!f
webhook_events.reference=f webhook_events.payload=x webhook_events.headers=x webhook_events.error_message=x
webhook_events.signature_header=t
webhook_outbox.payload=x webhook_outbox.last_error=x webhook_outbox.response_body=x
x402_transactions.authorization_code=t x402_transactions.wallet_address=c x402_transactions.tx_hash=f
x402_transactions.metadata=x
checkout_sessions.metadata=x commissions.metadata=x
ucp_checkout_sessions.request_json=x ucp_checkout_sessions.request_hash=f ucp_checkout_sessions.continue_url=l
ucp_checkout_sessions.ui_json=x
ucp_order_webhook_deliveries.payload_json=x ucp_order_webhook_deliveries.payload_hash=f
ucp_order_webhook_deliveries.last_error=x
"""


def test_the_marks_are_exactly_these():
    have = {f"{t}.{c}{'!' if m.held else '='}{m.kind}{m.how}"
            for t, columns in P.REGISTRY.items() for c, m in columns.items() if m is not None}
    want = set(MARKS.split())
    assert have == want, (
        f"\n\nmarks only in the registry (add them to MARKS): {sorted(have - want)}"
        f"\nmarks only in MARKS (a mark was dropped: put it back, or take it out of MARKS on purpose): "
        f"{sorted(want - have)}\n" + HOW_TO)


# --- queues ---------------------------------------------------------------------------------------

_QUEUE_COLUMN = re.compile(
    r"^(next_\w*_at|attempts|attempt_count|retry_count|claimed_by\w*|claimed_until|locked_\w+|lease\w*|send_at"
    r"|max_attempts|max_retries|pending_write)$")
#: Queue-shaped tables that act on no buyer, and why.
NOT_A_BUYER_QUEUE = {
    "agent_pdp_view_unbuildable_reap_audit": "product pages", "catalog_onboard_queue": "catalog",
    "citation_actions": "brand citations", "commerce_index_publication_jobs": "catalog index",
    "competitor_audit_runs": "brand audits", "conversion_click_claims": "a claim on a click, no worker reads it",
    "crawl_egress_pacer": "crawl pacing", "execution_routes": "store audits", "executor_runs": "brand audits",
    "external_seed_image_cache_jobs": "product images", "merchant_audit_runs": "brand audits",
    "payment_routes": "configuration", "payout_transactions": "payouts to agents, not buyers",
    "platform_import_tasks": "merchant imports", "prospect_products": "prospecting",
    "retailer_ingest_jobs": "catalog", "scheduler_job_slots": "scheduler bookkeeping",
    "verification_runs": "brand audits", "webhook_events": "inbound: nothing on a timer reads it",
    "_scrub_bak_runs_20260716": "a 2026-07-16 copy of brand audit runs on staging: no worker reads it",
}


def test_every_queue_is_counted_held_or_excused():
    handled = {w.table for w in P.WORK} | set(P.ROW_HOLDS)
    bad = [t for t, columns in P.REGISTRY.items()
           if any(_QUEUE_COLUMN.match(c) for c in columns) and t not in handled and t not in NOT_A_BUYER_QUEUE]
    assert not bad, f"\n\nqueue-shaped tables with no Work entry and no reason: {bad}\n" + HOW_TO
    assert set(NOT_A_BUYER_QUEUE) <= set(P.REGISTRY)


def test_the_work_and_the_row_holds_name_real_tables_and_columns():
    for work in P.WORK:
        assert work.state.startswith("'") or work.state in P.REGISTRY[work.table]
        for column, _ in work.sets:
            assert column in P.REGISTRY[work.table], (work.table, column)
        assert bool(work.sets) != (work.table in P.RAIL_TABLES), "a rail's rows are ended by its own statement"
        assert work.table not in P.HOLD_REASONS
    for table, hold in P.ROW_HOLDS.items():
        assert table in P.REGISTRY and hold.predicate
        assert hold.state.startswith("'") or hold.state in P.REGISTRY[table]
    for link in P.links():
        assert len(link.columns) == len(link.keys) and link.child != link.parent and (link.down or link.up), link
        assert set(link.columns) <= set(P.REGISTRY[link.child]) and set(link.keys) <= set(P.REGISTRY[link.parent]), link
        assert link.child not in _WHOLE_HOLD and link.parent not in _WHOLE_HOLD, link
    assert len(set(P.links())) == len(P.links())
    assert set(P.SCOPE) <= set(P.REGISTRY) and P.PARTIAL_HOLD <= set(P.HOLD_REASONS)


#: Every table with a payment, refund, deposit or dispute state in it, and why the ones with no hold have none.
_MONEY_COLUMN = re.compile(r"^(payment_status|payment_intent_id|psp_txn_id|charge_id|deposit_payment_intent|payment_token"
                           r"|capture_attempt|refund_status_raw|completion_attempted_at|pending_write)$")
NO_MONEY_HOLD = {
    "credit_ledger": "a merchant's credits", "merchant_credit_balance": "a merchant's credits",
    "refund_records": "held", "employee_shopify_orders": "a copy for staff, no payment is made from it",
}


def test_every_table_with_a_payment_in_it_has_a_hold_or_a_reason():
    bad = [t for t, columns in P.REGISTRY.items() if any(_MONEY_COLUMN.match(c) for c in columns)
           and t not in P.ROW_HOLDS and t not in NO_MONEY_HOLD]
    assert not bad, f"\n\ntables with a payment in them, no ROW_HOLDS entry and no reason: {bad}\n" + HOW_TO


#: A column of these names names another row: every table with one is linked to the table it names, or is excused
#: below. A new table with such a column fails until someone decides which.
_NAMES = {"order_id": ("orders",), "quote_id": ("quotes",), "payment_id": ("payments",),
          "intent_id": ("checkout_intents",), "checkout_id": ("readiness_checkout_sessions",),
          "checkout_session_id": ("checkout_sessions", "acp_checkout_sessions"), "booking_id": ("service_bookings",),
          "rail_purchase_id": ("reap_agentic_purchases", "a2a_rail_purchases", "shop_pay_purchases"), "refund_id": ("refund_records",),
          "card_id": ("agent_issued_cards",), "enrollment_id": ("reap_agentic_enrollments",),
          "purchase_id": ("agent_purchases", "reap_agentic_purchases", "a2a_rail_purchases"),
          "payment_intent_id": ("orders",), "member_id": ("a2a_rail_buyer_refs",)}
#: Tables with such a column that name something else by it, or nothing a hold is about.
_NAMES_SOMETHING_ELSE = {
    ("agent_issued_cards", "card_id"): "its own key", ("refund_records", "refund_id"): "its own key",
    ("service_bookings", "booking_id"): "its own key", ("orders", "payment_intent_id"): "its own column",
    ("a2a_rail_buyer_refs", "member_id"): "its own key",
    ("shop_pay_rail_stops", "purchase_id"): "a Shop Pay purchase (sp_), linked to shop_pay_purchases in _LINKS",
}
#: Names that look like a link and are not one: `session_id` is a browser or chat session, `buyer_ref` a person (the
#: one place a buyer_ref is followed, the rail's enrollment lookup, is written out in _LINKS), and transaction,
#: charge and order references are the payment provider's or the merchant's.
_NOT_LINKS = ("session_id", "buyer_ref", "transaction_id", "charge_id", "order_ref", "external_order_id")


def test_every_column_that_names_a_held_table_is_a_link():
    assert not set(_NAMES) & set(_NOT_LINKS)
    have = {(link.child, link.columns, link.parent) for link in P.links()}
    for table, columns in P.REGISTRY.items():
        for column, parents in _NAMES.items():
            if column in columns and (table, column) not in _NAMES_SOMETHING_ELSE and table not in _WHOLE_HOLD:
                for parent in parents:
                    if parent != table:
                        assert (table, (column,), parent) in have, (table, column, parent)


#: Column names that read like a buyer's. Each must be marked, or be in a table that is not about buyers,
#: or be excused one by one below.
_SUSPECT = re.compile(
    r"(^|_)(email|phone|address|last4|card_network|card_options|request_hash|request_body_hash"
    r"|request_fingerprint|user_ref|user_ref_hash|buyer_ref|hosted_url|buyer_action_url|ip|ip_address"
    r"|user_agent|recipient_name|customer_name|payload|raw_payload|request_json|password_hash|password_salt"
    r"|refresh_token\w*|body|body_redacted|normalized_query|pregnancy_\w+|lactation_\w+|request_data|response_data)($|_)")
#: Merchants, employees, partners, agent developers, and machine payloads about products or billing.
_NOT_BUYERS = {
    "agent_alerts", "agent_api_keys", "agent_beneficiaries", "agent_center_demo_fixtures",
    "agent_center_issue_resolution_plans", "agent_center_issues", "agent_center_merchant_stores",
    "agent_center_production_validation_runs", "agent_center_scan_targets", "agent_center_usage_events",
    "agent_payout_history", "agent_payout_settings", "agent_wallets", "agents", "beauty_product_profiles", "canonical_inventory_snapshots", "canonical_offers",
    "canonical_product_sources", "canonical_products", "canonical_variants", "catalog_offers",
    "catalog_onboard_queue", "catalog_payment_incentives", "catalog_products", "catalog_skus",
    "channel_partners", "employees", "evidence_items",
    "executor_runs", "external_seed_corrections", "governance_actions_log",
    "llm_probe_runs", "mcp_oauth_consents", "merchant_onboarding", "merchant_portal_preferences", "merchant_pdp_contributions", "merchant_stores",
    "merchant_wallets", "merchants", "partner_contacts", "partner_send_log",
    "pdp_identity_listing", "pdp_identity_override", "pdp_module_versions", "product_enrichment",
    "readiness_findings", "reco_recall_pool_cache", "report_projections", "service_providers",
    "settlement_snapshots", "surface_listing_errors", "surface_listing_receipts",
    # A granted feed's copy of a source's products (migration 335): product records, never a buyer's.
    "ucp_feed_records",
    # The customer service address each store publishes on its own site (migration 343): a store's, never a buyer's.
    "store_support_contacts",
    # A 2026-07-16 copy of brand audit tasks on staging (merchant_tasks' shape: its body is excused there too).
    "_scrub_bak_tasks_20260716",
    # The merchant-facing Agent Center's own schema on staging: merchants' stores, scans, issues and diagnoses.
    # Outside `public`, so they cannot hold a mark (parse_registry) and are never counted or cleared.
    "agent_center.agent_center_checkout_verification_diagnoses", "agent_center.agent_center_demo_fixtures",
    "agent_center.agent_center_gmv_assurance_snapshots", "agent_center.agent_center_issue_resolution_plans",
    "agent_center.agent_center_issues", "agent_center.agent_center_merchant_stores",
    "agent_center.agent_center_offer_execution_diagnoses", "agent_center.agent_center_product_understanding_diagnoses",
    "agent_center.agent_center_production_validation_runs", "agent_center.agent_center_scan_targets",
    "agent_center.agent_center_usage_events",
}
#: Opaque ids Pivota minted and never derived from the buyer, hashes of OUR payload, and merchant facts.
_EXCUSED = {
    "reap_agentic_enrollments.buyer_ref", "reap_agentic_purchases.buyer_ref",
    "reap_agentic_enrollments.hosted_url_expires_at", "reap_agentic_enrollments.hosted_url_expiry_invalid",
    "reap_agentic_purchases.hosted_url_expires_at", "reap_agentic_buyer_refs.reap_buyer_ref",
    "shop_users.email_verified_at",
    # Booleans: what the buyer asked to have saved.
    "buyer_save_challenges.save_email", "buyer_save_challenges.save_address",
    # A merchant's reply, staff and policy text, and Pivota's own audit queries (services/niche_recurrence.py).
    "review_replies.body", "pcs_shop_policies.body_html", "niche_query_recurrence.normalized_query",
    "niche_target_outcomes.normalized_query",
    "action_plan_items.body", "gsc_oauth_tokens.refresh_token_enc", "merchant_tasks.body",
    # The member of staff who did it.
    "employee_audit_logs.actor_email", "seller_admission_seller_clears.cleared_by_email",
}


def test_every_column_that_reads_like_a_buyers_is_marked_or_excused():
    bad = [
        f"{table}.{column}" for table, columns in P.REGISTRY.items() if table not in _NOT_BUYERS
        for column, mark in columns.items()
        if mark is None and _SUSPECT.search(column) and f"{table}.{column}" not in _EXCUSED]
    assert not bad, f"\n\nmark these, or add them to _EXCUSED (a table about nobody who buys: _NOT_BUYERS): {bad}\n" + HOW_TO


def test_the_excuses_are_in_use():
    assert _NOT_BUYERS <= set(P.REGISTRY), _NOT_BUYERS - set(P.REGISTRY)
    for name in _EXCUSED:
        table, column = name.split(".")
        assert P.REGISTRY[table][column] is None, name
    for table in _NOT_BUYERS:
        assert not any(P.REGISTRY[table].values()), f"{table} has a mark: it is about buyers"


@pytest.mark.parametrize("table,columns", [
    ("a2a_rail_purchases", "buyer_email shipping_address card_options card_last4 buyer_action_url"),
    ("a2a_rail_buyer_refs", "agent_user_ref_hash"),
    ("reap_agentic_purchases", "buyer_email shipping_address hosted_url return_url agent_user_ref_hash"),
    ("reap_agentic_enrollments", "card_last4 card_network hosted_url"),
    ("agent_purchases", "agent_user_ref_hash routing_plan"),
    ("agent_purchase_events", "payload"),
    ("agent_webhook_deliveries", "payload response_body last_error request_headers"),
    ("surface_click_events", "destination_url ip user_agent context"),
    ("orders", "customer_name customer_email shipping_address client_secret tracking_url"),
])
def test_the_rail_tables_are_marked_and_cleared(table, columns):
    for column in columns.split():
        mark = P.REGISTRY[table][column]
        assert mark is not None and not mark.held, (table, column)


def test_what_must_not_change_is_held():
    held = {t for t, columns in P.REGISTRY.items() if any(m and m.held for m in columns.values())}
    assert held == set(P.HOLD_REASONS)
    assert {"a2a_rail_manual_resolution_audit", "reap_agentic_purchase_keys", "agent_purchase_consents",
            "reap_checkout_dispatch_events", "reap_unopened_attempt_retirements", "vic_authorizations", "vic_operations"} <= held
    assert P.REGISTRY["reap_agentic_purchase_keys"]["request_hash"].held
    for table in held - P.PARTIAL_HOLD:
        assert not any(m and not m.held for m in P.REGISTRY[table].values()), f"{table} mixes held and cleared"


def test_no_statement_deletes_and_none_is_built_for_a_held_table():
    src = SCRIPT.read_text()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and not re.search(r"[a-z]\. ", node.value):
            assert not re.search(r"\b(DELETE|TRUNCATE|DROP|ALTER|DISABLE)\b", node.value), node.value[:80]
    column = P.Column(False, "S", "text", False)
    for table, marks in P.REGISTRY.items():
        if table in P.HOLD_REASONS and table not in P.PARTIAL_HOLD:
            plan = P.plan_table(table, marks, {table: {name: column for name in marks}})
            assert plan.update is None, table
            assert not re.search(rf"UPDATE\s+(public\.)?\"?{table}\b", src), table


def test_one_held_column_holds_its_whole_table():
    """Whatever else is marked beside it, and whatever work the table may have."""
    column = P.Column(False, "S", "text", False)
    marks = {"a": P.Mark(True, "f", ""), "b": P.Mark(False, "c", "")}
    table = "reap_agentic_purchase_keys"
    plan = P.plan_table(table, marks, {table: {"a": column, "b": column}})
    assert plan.update is None and all(c.held for c in plan.counts)
    partial = sorted(P.PARTIAL_HOLD)[0]
    plan = P.plan_table(partial, marks, {partial: {"a": column, "b": column}})
    assert '"b" = CASE' in plan.update and '"a"' not in plan.update


def test_a_mark_on_a_table_outside_public_is_refused():
    with pytest.raises(ValueError, match="outside public"):
        P.parse_registry("other.t: id note=x")
    assert P.parse_registry("other.t: id note") == {"other.t": {"id": None, "note": None}}


def test_a_table_outside_public_is_known_only_by_its_exact_line_and_never_planned():
    schema = {"agent_center.agent_center_issues": {c: None for c in P.REGISTRY["agent_center.agent_center_issues"]},
              "agent_center.not_listed": {"id": None}, "other.agent_center_issues": {"id": None}}
    assert P.unknown(schema, P.REGISTRY) == ["table agent_center.not_listed", "table other.agent_center_issues"]
    grown = {"agent_center.agent_center_issues": dict(schema["agent_center.agent_center_issues"], new_col=None)}
    assert P.unknown(grown, P.REGISTRY) == ["column agent_center.agent_center_issues.new_col"]
    assert all("." not in plan.table for plan in P.make_plans({t: {} for t in P.REGISTRY}))


def test_a_table_outside_public_is_left_out_even_where_a_line_would_plan_or_link_it(monkeypatch):
    """Today no agent_center line has a mark or a column that links: these guards hold for the line that would."""
    dotted = "other.t"
    registry = dict(P.REGISTRY)
    registry[dotted] = {"order_id": None, "buyer_email": P.Mark(False, "c", "")}
    monkeypatch.setattr(P, "REGISTRY", registry)
    column = P.Column(False, "S", "text", False)
    schema = {t: {c: column for c in columns} for t, columns in registry.items()}
    assert not [link for link in P.links() if dotted in (link.child, link.parent)]
    assert dotted not in P.held_tables(schema)
    assert dotted not in {plan.table for plan in P.make_plans(schema)}
    assert not [sql for sql in P.lock_statements(schema, P.make_plans(schema)) if dotted in sql]


def test_no_statement_names_a_table_outside_public():
    """The staging scrub of 2026-12-08 aborted at its locks: they named public."agent_center.agent_center_..."."""
    column = P.Column(False, "S", "text", False)
    schema = {t: {c: column for c in columns} for t, columns in P.REGISTRY.items()}
    dotted = sorted(t for t in schema if "." in t)
    assert dotted and not any(P.in_public(t) for t in dotted)
    plans = P.make_plans(schema)
    statements = P.lock_statements(schema, plans) + [P.seed_sql(t, schema) or "" for t in P.held_tables(schema)]
    statements += [sql for link in P.links() for sql in (P.step_sql(link, True), P.orphan_sql(link))]
    statements += [sql for p in plans for sql, _ in P.count_sql(p)] + [p.update or "" for p in plans]
    for name in dotted:
        assert not [sql for sql in statements if name in sql], name
    assert all(P.in_public(t) for t in P.held_tables(schema) + P.written_tables(schema, plans))
    assert all(P.in_public(link.child) and P.in_public(link.parent) for link in P.links())


@pytest.mark.parametrize("text", [
    "t: a b\nt: a", "t: a a", "t: a=", "t: a=z", "t: a!", "t: a=cq", "t:", "t", "t: a=c a", "t: =c", "t: a=cu",
])
def test_an_unreadable_registry_raises(text):
    with pytest.raises(ValueError):
        P.parse_registry(text)


_KEY = P.Column(True, "S", "text", True)


@pytest.mark.parametrize("length,clear", [
    (0, "substr(md5(COALESCE(CAST(\"id\" AS TEXT), '')), 1, 32)"), (41, "1, 32)"), (40, "1, 31)"), (25, "1, 16)"),
    (24, None), (4, None),
])
def test_a_unique_clear_value_always_fits_its_column(length, clear):
    columns = {"id": _KEY, "a": P.Column(True, "S", "varchar", False, True, False, length)}
    if clear is None:
        with pytest.raises(P.NoPlan, match="no room"):
            P._clear_value("t", "a", P.Mark(False, "f", ""), columns)
    else:
        assert P._clear_value("t", "a", P.Mark(False, "f", ""), columns).endswith(clear)


def test_a_unique_column_of_a_table_with_a_two_column_key_has_no_clear_value():
    two = {"id": _KEY, "k": _KEY, "a": P.Column(True, "S", "text", False, True)}
    none = {"a": P.Column(True, "S", "text", False, True)}
    for columns in (two, none):
        with pytest.raises(P.NoPlan, match="one-column primary key"):
            P._clear_value("t", "a", P.Mark(False, "f", ""), columns)


@pytest.mark.parametrize("type_name", ["json", "jsonb"])
@pytest.mark.parametrize("how", ["", "a"])
def test_a_unique_json_column_has_no_clear_value(type_name, how):
    """Every row would get the same one."""
    columns = {"id": _KEY, "a": P.Column(True, "U", type_name, False, True)}
    with pytest.raises(P.NoPlan, match="UNIQUE column of this type"):
        P._clear_value("t", "a", P.Mark(False, "x", how), columns)


@pytest.mark.parametrize("how,length,ok", [("s", 8, True), ("s", 7, False), ("h", 64, True), ("h", 63, False),
                                           ("s", 0, True), ("h", 0, True)])
def test_a_constant_clear_value_fits_its_column(how, length, ok):
    columns = {"a": P.Column(False, "S", "varchar", False, False, False, length)}
    if ok:
        assert P._clear_value("t", "a", P.Mark(False, "f", how), columns) in ("'scrubbed'", "'" + "0" * 64 + "'")
    else:
        with pytest.raises(P.NoPlan, match="no room"):
            P._clear_value("t", "a", P.Mark(False, "f", how), columns)


@pytest.mark.parametrize("column,mark,message", [
    (P.Column(True, "S", "text", True), P.Mark(False, "c", ""), "primary key"),
    (P.Column(True, "N", "int8", False), P.Mark(False, "c", ""), "no clear value"),
    (P.Column(True, "S", "text", False, True), P.Mark(False, "c", ""), "one-column primary key"),
])
def test_a_column_with_no_safe_clear_value_raises(column, mark, message):
    with pytest.raises(P.NoPlan, match=message):
        P.plan_table("t", {"a": mark}, {"t": {"a": column}})


# --- every part of the verdict is needed ------------------------------------------------------------


_PARTS = ["unknown", "missing", "live", "buyer", "held", "stale", "unreadable", "not_covered"]


@pytest.mark.parametrize("key", _PARTS)
def test_each_finding_alone_is_a_stop(key):
    empty = {k: [] for k in _PARTS}
    assert P.is_clear(empty) and not P.scrubbable(empty)
    assert not P.is_clear({**empty, key: ["x"]})
    assert P.scrubbable({**empty, key: ["x"]}) == (key in ("live", "buyer", "stale"))


# --- the packer --------------------------------------------------------------------------------------


def test_the_packed_program_fits_one_argument_and_is_the_same_program():
    packed = subprocess.run([sys.executable, str(PACKER), str(SCRIPT)], capture_output=True, text=True, check=True)
    program = packed.stdout.rstrip("\n")
    assert len(program) < 120_000
    assert packed.stderr.strip() == (
        "pack_inline_program: reap_staging_preflight.py sha256 " + hashlib.sha256(SCRIPT.read_bytes()).hexdigest())
    for forbidden in (chr(64), "|", "\n"):  # the at-sign rule, and the runner's --args delimiter
        assert forbidden not in program
    # Run as the job runs it: `python -c <program> <args>`. No DATABASE_URL: it aborts by itself.
    for args, said in ((["census"], "ABORT: DATABASE_URL is not set"), (["apply"], "usage: census")):
        run = subprocess.run([sys.executable, "-c", program, *args], capture_output=True, text=True, env={})
        assert run.returncode == P.EXIT_ABORT and said in run.stdout, run
    import base64
    import zlib

    body = re.search(r"b64decode\('([^']+)'\)", program).group(1)
    assert zlib.decompress(base64.b64decode(body)) == SCRIPT.read_bytes()


def test_the_packer_refuses_a_file_that_does_not_compile_or_fit(tmp_path):
    (tmp_path / "bad.py").write_text("def (")
    assert subprocess.run([sys.executable, str(PACKER), str(tmp_path / "bad.py")],
                          capture_output=True).returncode != 0
    packer = _load(PACKER, "pack_inline_program_under_test")
    import os

    with pytest.raises(SystemExit):
        packer.pack(b"x = '" + os.urandom(80_000).hex().encode() + b"'", "big.py")


# --- SQLite ----------------------------------------------------------------------------------------


class _Tx:
    """asyncpg's Transaction on sqlite3: nested ones are savepoints."""

    def __init__(self, conn):
        self.conn = conn

    async def start(self):
        self.conn.depth += 1
        self.name = f"t{self.conn.depth}"
        self.conn.raw.execute(f"SAVEPOINT {self.name}")

    async def commit(self):
        self.conn.depth -= 1
        self.conn.raw.execute(f"RELEASE {self.name}")

    async def rollback(self):
        self.conn.depth -= 1
        self.conn.raw.execute(f"ROLLBACK TO {self.name}")
        self.conn.raw.execute(f"RELEASE {self.name}")

    async def __aenter__(self):
        await self.start()

    async def __aexit__(self, kind, *_rest):
        await (self.rollback() if kind else self.commit())


class SqliteConn:
    """The tool's statements on SQLite: the schema lives in an attached database named `public`; the
    catalog reads are answered from PRAGMAs and the Postgres-only spellings are translated."""

    def __init__(self, image=None):
        self.raw = sqlite3.connect(":memory:", isolation_level=None)
        self.raw.execute("ATTACH ':memory:' AS public")
        if image is not None:
            self.raw.deserialize(image, name="public")
        self.raw.row_factory = sqlite3.Row
        self.raw.create_function("md5", 1, lambda text: hashlib.md5(text.encode()).hexdigest())
        self.depth = 0
        self._schema = None

    def _rows(self, sql, args):
        sql = sql.replace("clock_timestamp()", "CURRENT_TIMESTAMP").replace("now()", "CURRENT_TIMESTAMP")
        # The closure's step names its rows in one parameter: on SQLite, a JSON array of them.
        sql = re.sub(r"(\w+)\.ctid = ANY\(CAST\(string_to_array\(\$1, ' '\) AS tid\[\]\)\)",
                     r"""CAST(\1.rowid AS TEXT) IN (SELECT value FROM json_each('["' || replace(?, ' ', '","') || '"]'))""",
                     sql)
        sql = re.sub(r"\bctid\b", "rowid", sql)
        cursor = self.raw.execute(sql, tuple(args))
        return [dict(r) for r in cursor.fetchall()], cursor.rowcount

    def tables(self):
        return [r[0] for r in self.raw.execute("SELECT name FROM public.sqlite_master WHERE type = 'table'")]

    async def fetch(self, sql, *args):
        if sql == P._LIVE_SCHEMA:
            rows = []
            for t in self.tables():
                if t == "sqlite_sequence":
                    continue
                unique = set()
                for index in self.raw.execute(f'PRAGMA public.index_list("{t}")').fetchall():
                    if index["unique"]:
                        unique |= {r["name"] for r in self.raw.execute(f'PRAGMA public.index_info("{index["name"]}")')}
                rows += [
                    {"schema_name": "public", "table_name": t, "column_name": c["name"],
                     "not_null": bool(c["notnull"]), "type_category": "N" if "INT" in c["type"].upper() else "S",
                     "type_name": "jsonb" if "JSON" in c["type"].upper() else "text", "in_key": bool(c["pk"]),
                     "in_unique": c["name"] in unique and not c["pk"], "nulls_collide": False,
                     "max_length": 0}
                    for c in self.raw.execute(f'PRAGMA public.table_info("{t}")')]
            return rows
        if sql == P._LIVE_DATABASES:
            return [{"name": "pivota", "bytes": 1}]
        if sql == P._LIVE_LARGE_OBJECTS:
            return [{"n": 0}]
        if sql in (P._STATISTICS, P._MOVES):
            return []
        return self._rows(sql, args)[0]

    async def fetchval(self, sql, *args):
        if "pg_roles" in sql:
            return 1
        return "pivota" if "current_database" in sql else False

    async def execute(self, sql, *args):
        if sql.startswith(("SET ", "LOCK TABLE ", "ANALYZE ")):
            return sql.split()[0]
        return f"UPDATE {self._rows(sql, args)[1]}"

    def transaction(self, **_kw):
        return _Tx(self)

    async def close(self, timeout=None):
        pass

    def snapshot(self):
        return {t: [tuple(r) for r in self.raw.execute(f'SELECT * FROM public."{t}"')] for t in self.tables()}


@pytest.fixture(scope="module")
def lite_image():
    """Every registry table, its columns nullable TEXT, with the rails' own SQLite DDL where they have one. Built
    ONCE: each test gets a copy of these bytes."""
    import db.a2a_rail_ledger as a2a
    import db.agent_purchase_events as events
    import db.agent_purchase_ledger as parents
    import db.shop_pay_rail_ledger as shop_pay

    conn = SqliteConn()
    real = {
        "a2a_rail_purchases": a2a._CREATE_PURCHASES_SQLITE, "a2a_rail_buyer_refs": a2a._CREATE_BUYER_REFS_SQLITE,
        "agent_purchases": parents._CREATE_TABLE_SQLITE, "agent_purchase_events": events._CREATE_TABLE_SQLITE,
        "shop_pay_purchases": shop_pay._CREATE_PURCHASES_SQLITE,
    }
    conn.raw.execute("BEGIN")
    for table, ddl in real.items():
        conn.raw.execute(ddl.replace(f"EXISTS {table}", f"EXISTS public.{table}"))
    for table, columns in P.REGISTRY.items():
        if table not in real:
            conn.raw.execute(f'CREATE TABLE public."{table}" (' + ", ".join(f'"{c}" TEXT' for c in columns) + ")")
    have = {r["name"] for r in conn.raw.execute("PRAGMA public.table_info(a2a_rail_purchases)")}
    for column in P.REGISTRY["a2a_rail_purchases"]:
        if column not in have:
            conn.raw.execute(f"ALTER TABLE public.a2a_rail_purchases ADD COLUMN {column} TEXT")
    conn.raw.execute("CREATE UNIQUE INDEX public.uq_refs ON a2a_rail_buyer_refs (agent_id, agent_user_ref_hash)")
    conn.raw.execute("COMMIT")
    image = conn.raw.serialize(name="public")
    conn.raw.close()
    return image


@pytest.fixture
def lite(lite_image):
    conn = SqliteConn(lite_image)
    yield conn
    conn.raw.close()


async def _staging():
    return "pivota-staging"


def _run(conn, *argv):
    lines = []

    async def connect(**_kw):
        return conn

    env = {"PIVOTA_ENV": "staging", "DATABASE_URL": "postgresql://u:pw" + chr(64) + STAGING_DB_IP + ":5432/pivota",
           "EXPECTED_DB_PRIVATE_HOST": STAGING_DB_IP, "EXPECTED_DB_NAME": "pivota"}
    code = asyncio.run(P.main(list(argv), env, connect=connect, project_id=_staging,
                              out=lines.append))
    assert BUYER not in "\n".join(lines)
    return code, lines


#: A row nothing would act on and no hold covers, so that every column of it may be cleared.
_QUIET = {
    "ap2_transactions": {"status": "refunded"}, "transactions": {"status": "paid"},
    "stripe_events": {"status": "processed"}, "webhook_events": {"status": "processed"},
    "checkout_sessions": {"status": "completed"}, "readiness_checkout_sessions": {"status": "state_synced"},
    "after_sales_cases": {"status": "closed"}, "return_records": {"status": "closed"},
    "dispute_records": {"status": "won"}, "service_bookings": {"status": "expired"},
    "reap_agentic_purchases": {"state": "completed"}, "reap_agentic_enrollments": {"status": "dead"},
    "password_reset_tokens": {"used": "1"}, "catalog_sync_events": {"status": "processed"}, "buyer_save_challenges": {"redeemed_at": "2026"},
    "a2a_rail_purchases": {"state": "completed", "our_price_minor": 5, "quantity": 1},
    # Ended (a row is ended exactly when terminal_at is set), so it holds no token: the ledger's CHECK refuses one on
    # an ended row. The token is covered with the live rows (_LIVE), where the scrub clears it.
    "shop_pay_purchases": {"state": "refused", "terminal_at": "2026", "buyer_token_ciphertext": None,
                           "our_price_minor": 5, "quantity": 1, "market": "US"},
    "acp_checkout_sessions": {"status": "completed"}, "acp_delegate_allowances": {"used": 1},
    "agent_issued_cards": {"status": "revoked"}, "agent_purchase_events": {"event_type": "purchase.failed",
                                                                           "status": "handed_over"},
    "agent_purchases": {"rail": "a2a", "executor": "rail_managed"}, "agent_webhook_deliveries": {"status": "delivered"},
    "authorization_tokens": {"used_at": "2026"}, "aurora_auth_challenges": {"consumed_at": "2026"},
    "delegate_tokens": {"used": "1"}, "mandates": {"status": "revoked"}, "merchant_order_sync_jobs": {"status": "done"},
    "merchant_webhook_deliveries": {"status": "delivered"}, "orders": {"payment_status": "paid"},
    "payment_attempts": {"status": "succeeded"}, "payments": {"status": "succeeded"},
    "refund_records": {"status": "completed"}, "refund_retry_queue": {"retry_count": 3, "max_retries": 3},
    "reviews_invitation_send_jobs": {"status": "sent"}, "service_booking_notifications_outbox": {"status": "sent"},
    "shop_account_links": {"status": "revoked"}, "shop_checkouts": {"outcome": "canceled"},
    "shop_link_attempts": {"consumed_at": "2026"}, "shop_login_otps": {"consumed_at": "2026"},
    "webhook_outbox": {"status": "completed"}, "x402_transactions": {"status": "settled"},
    "ucp_checkout_sessions": {"status": "completed"}, "ucp_order_webhook_deliveries": {"status": "delivered"},
}


def _put(conn, table, **values):
    """One row; every marked column holds a value unless `values` says otherwise."""
    n = conn.raw.execute(f'SELECT count(*) FROM public."{table}"').fetchone()[0]
    row = {c: f"{BUYER}{n}" for c, mark in P.REGISTRY[table].items() if mark is not None}
    for c in conn.raw.execute(f'PRAGMA public.table_info("{table}")').fetchall():
        if (c["notnull"] or c["pk"]) and c["dflt_value"] is None and c["name"] not in row:
            row[c["name"]] = 1 if "INT" in c["type"].upper() else f"x{n}" if c["pk"] else "x"
    row.update(_QUIET.get(table, {}))
    if table == "shop_link_attempts":
        row["state_hash"] = None
    if table == "service_bookings":
        row["deposit_payment_intent"] = None  # a deposit holds the booking: covered with the money rows
    if table in P.RAIL_TABLES:
        row["id"] = f"{table[:4]}{n}"  # the primary key on Postgres: a held rail row is found again by it
    row.update(values)
    names = [c for c in row if row[c] is not None or c in values]
    conn.raw.execute(f'INSERT INTO public."{table}" (' + ", ".join(f'"{c}"' for c in names) + ") VALUES ("
                     + ", ".join("?" * len(names)) + ")", [row[c] for c in names])


_MARKED = sorted(t for t, columns in P.REGISTRY.items() if any(columns.values()))
#: A value in these makes the row live or held by itself: covered with those rows.
_ELSEWHERE = {("shop_link_attempts", "state_hash"), ("service_bookings", "deposit_payment_intent"),
              # A Shop Pay token is held only by a live row (the ledger's CHECK): covered with the live rows (_LIVE).
              ("shop_pay_purchases", "buyer_token_ciphertext")}
_WHOLE_HOLD = sorted(set(P.HOLD_REASONS) - P.PARTIAL_HOLD)


def _cleared(value):
    return value in (None, "", "{}", "[]", "scrubbed", "0" * 64) or str(value).startswith("scrubbed:")


def test_sqlite_an_empty_database_is_clear(lite):
    code, lines = _run(lite, "census")
    assert code == P.EXIT_OK, lines


@pytest.mark.parametrize("table", _MARKED)
def test_sqlite_each_marked_column_alone_is_named_and_cleared_or_held(lite, table):
    required = {c["name"] for c in lite.raw.execute(f'PRAGMA public.table_info("{table}")') if c["notnull"]}
    plan = P.plan_table(table, P.REGISTRY[table], asyncio.run(P.live_schema(lite)))
    for column, mark in P.REGISTRY[table].items():
        if mark is None or (table, column) in _ELSEWHERE:
            continue
        # Every other marked column empty, unless the table requires it.
        lite.raw.execute(f'DELETE FROM public."{table}"')
        _put(lite, table, **{c: ("" if c in required else None)
                             for c, m in P.REGISTRY[table].items() if m is not None and c != column})
        before = lite.snapshot()[table]
        held = mark.held or table in _WHOLE_HOLD
        counts = [c for c in plan.counts if c.column == column]
        n = {bool(c.held): lite.raw.execute(
            f'SELECT count(CASE WHEN {c.predicate} THEN 1 END) FROM public."{table}"').fetchone()[0] for c in counts}
        assert n.get(held) == 1 and not n.get(not held), (column, n)
        if plan.update is None:
            assert held
            continue
        lite._rows(plan.update, ())
        if held:
            assert lite.snapshot()[table] == before
        else:
            assert _cleared(lite.raw.execute(f'SELECT "{column}" FROM public."{table}"').fetchone()[0])
            assert [lite.raw.execute(f'SELECT count(CASE WHEN {c.predicate} THEN 1 END) FROM public."{table}"'
                                     ).fetchone()[0] for c in counts] == [0] * len(counts)


def test_sqlite_the_census_names_every_marked_column(lite):
    for table in _MARKED:
        _put(lite, table)
    code, lines = _run(lite, "census")
    assert code == P.EXIT_STOP
    for table in _MARKED:
        for column, mark in P.REGISTRY[table].items():
            if mark is None or (table, column) in _ELSEWHERE:
                continue
            prefix = "HELD " if mark.held or table in _WHOLE_HOLD else "buyer data "
            assert any(ln.startswith(f"{prefix}{table}.{column} 1 ") for ln in lines), (table, column)


def test_sqlite_the_scrub_clears_what_it_may_and_stops_on_what_it_may_not(lite):
    for table in _MARKED:
        _put(lite, table)
        if table != "reap_agentic_purchase_keys":
            _put(lite, table)  # two rows: a constant written to a unique column would collide
    before = lite.snapshot()
    assert _run(lite, "scrub")[0] == P.EXIT_STOP
    assert lite.snapshot() == before
    code, lines = _run(lite, "scrub", "--apply")
    after = lite.snapshot()
    assert code == P.EXIT_STOP, lines[-1]
    tail = lines[lines.index(next(ln for ln in lines if ln.startswith("scrubbed "))):]
    assert not [ln for ln in tail if ln.startswith("buyer data")]
    assert {ln.split()[1].split(".")[0] for ln in tail if ln.startswith("HELD ")} == set(P.HOLD_REASONS)
    for table in before:
        assert len(after[table]) == len(before[table]), table
        if table in _WHOLE_HOLD:
            assert after[table] == before[table], table
        elif table not in P.PARTIAL_HOLD:
            assert BUYER not in str(after[table]), table


def test_sqlite_without_held_rows_the_scrub_ends_clear_and_a_second_one_does_nothing(lite):
    for table in _MARKED:
        if table not in P.HOLD_REASONS:
            _put(lite, table)
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_OK and lines[-1].startswith("CLEAR"), lines
    once = lite.snapshot()
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_OK and "nothing to scrub" in lines and lite.snapshot() == once


@pytest.mark.parametrize("ddl,name", [
    ("CREATE TABLE public.a_new_table (id int)", "table a_new_table"),
    ("ALTER TABLE public.a2a_rail_purchases ADD COLUMN buyer_phone text", "column a2a_rail_purchases.buyer_phone"),
    ("ALTER TABLE public.catalog_products ADD COLUMN flag int", "column catalog_products.flag"),
])
def test_sqlite_an_unrecognised_table_or_column_blocks_everything(lite, ddl, name):
    lite.raw.execute(ddl)
    _put(lite, "orders")
    before = lite.snapshot()
    for argv in (("census",), ("scrub",), ("scrub", "--apply")):
        code, lines = _run(lite, *argv)
        assert code == P.EXIT_STOP and any(ln.startswith(f"UNKNOWN {name}:") for ln in lines), lines
    assert lines[-1].endswith("nothing was written") and lite.snapshot() == before


@pytest.mark.parametrize("table", P.REQUIRED_TABLES)
def test_sqlite_a_missing_rail_table_is_a_stop(lite, table):
    lite.raw.execute(f"DROP TABLE public.{table}")
    _put(lite, "orders")
    before = lite.snapshot()
    for argv in (("census",), ("scrub", "--apply")):
        code, lines = _run(lite, *argv)
        assert code == P.EXIT_STOP and f"MISSING table {table}" in lines
    assert lite.snapshot() == before


#: table, a row of it that is live, and what is left of the row's state when a scrub has ended it.
_LIVE = [
    ("a2a_rail_purchases", {"state": "opened"}, {"state": "expired"}),
    ("shop_pay_purchases", {"state": "awaiting_pay", "terminal_at": None, "buyer_token_ciphertext": "tc1.k.x"},
     {"state": "expired", "buyer_token_ciphertext": None}),
    ("agent_purchase_events", {"status": "pending"}, {"status": "abandoned"}),
    ("agent_webhook_deliveries", {"status": "pending"}, {"status": "failed"}),
    ("agent_webhook_deliveries", {"status": "retrying", "next_retry_at": "2026"}, {"next_retry_at": None}),
    ("merchant_webhook_deliveries", {"status": "pending"}, {"status": "failed"}),
    ("merchant_webhook_deliveries", {"status": "retrying", "next_retry_at": "2026"}, {"next_retry_at": None}),
    ("webhook_outbox", {"status": "pending"}, {"status": "failed"}),
    ("webhook_outbox", {"status": "a_word_nobody_knows"}, {"status": "failed"}),
    ("merchant_order_sync_jobs", {"status": "pending"}, {"status": "failed"}),
    ("merchant_order_sync_jobs", {"status": "running", "claimed_by_worker": "w"}, {"claimed_by_worker": None}),
    ("reviews_invitation_send_jobs", {"status": "pending"}, {"status": "cancelled"}),
    ("reviews_invitation_send_jobs", {"status": "processing"}, {"status": "cancelled"}),
    ("service_booking_notifications_outbox", {"status": "manual_pending"}, {"status": "failed"}),
    ("shop_account_links", {"status": "active"}, {"status": "revoked", "refresh_token_ct": None}),
    ("shop_account_links", {"status": "needs_reconnect"}, {"status": "revoked", "claimed_sub_hash": None}),
    ("shop_link_attempts", {"state_hash": BUYER, "consumed_at": None}, {"state_hash": None, "code_verifier_ct": None}),
    ("shop_link_attempts", {"state_hash": BUYER, "consumed_at": "2026"}, {"state_hash": None}),
    ("aurora_auth_sessions", {"revoked_at": None}, {}),
    ("aurora_auth_challenges", {"consumed_at": None}, {}),
    ("shop_login_otps", {"consumed_at": None, "channel": "email"}, {}),
    ("shop_login_otps", {"consumed_at": None, "channel": "sms"}, {}),
    ("mcp_oauth_refresh", {"revoked_at": None}, {}),
    ("mcp_oauth_codes", {"consumed_at": None}, {}),
    ("reap_agentic_purchases", {"state": "quoting", "dispatch_tracking_version": 1}, {"state": "refused"}),
    ("reap_agentic_purchases", {"state": "awaiting_approval", "dispatch_tracking_version": 1}, {"state": "refused"}),
    ("reap_agentic_purchases", {"state": "resolving", "dispatch_tracking_version": None}, {"state": "refused"}),
    ("reap_agentic_purchases", {"state": "needs_enrollment", "dispatch_tracking_version": 0}, {"state": "refused"}),
    ("reap_agentic_purchases", {"state": "quoting", "dispatch_tracking_version": 1, "last_error_code": "other"},
     {"state": "refused", "hosted_url": None}),
    ("reap_agentic_enrollments", {"status": "pending"}, {"status": "dead"}),
    ("reap_agentic_enrollments", {"status": "active"}, {"status": "dead"}),
    ("agent_webhook_deliveries", {"status": "a_word_nobody_knows"}, {"status": "failed"}),
    ("merchant_webhook_deliveries", {"status": "a_word_nobody_knows"}, {"status": "failed"}),
    ("merchant_order_sync_jobs", {"status": "a_word_nobody_knows"}, {"status": "failed"}),
    ("reviews_invitation_send_jobs", {"status": "a_word_nobody_knows"}, {"status": "cancelled"}),
    ("service_booking_notifications_outbox", {"status": "a_word_nobody_knows"}, {"status": "failed"}),
    ("mandates", {"status": "pending"}, {"status": "revoked"}),
    ("mandates", {"status": "a_word_nobody_knows"}, {"status": "revoked"}),
    ("delegate_tokens", {"used": None}, {"used": "1"}),
    ("catalog_sync_events", {"status": "pending"}, {"status": "failed"}),
    ("catalog_sync_events", {"status": "a_word_nobody_knows"}, {"status": "failed"}),
    ("password_reset_tokens", {"used": "0"}, {"used": "1"}),
    ("password_reset_tokens", {"used": None}, {"used": "1"}),
    ("buyer_save_challenges", {"redeemed_at": None, "expires_at": "2999-01-01"}, {}),
    ("mandates", {"status": "active"}, {"status": "revoked"}),
    ("authorization_tokens", {"used_at": None}, {}),
    ("delegate_tokens", {"used": "0"}, {"used": "1"}),
    ("acp_delegate_allowances", {"used": None}, {"used": "1"}),
    ("ucp_order_webhook_deliveries", {"status": "pending"}, {"status": "failed"}),
    ("ucp_order_webhook_deliveries", {"status": "a_word_nobody_knows"}, {"status": "failed"}),
    ("ucp_order_webhook_deliveries", {"status": None}, {"status": "failed"}),
]


def test_sqlite_every_kind_of_live_row_is_tried():
    assert {t for t, _, _ in _LIVE} == {w.table for w in P.WORK}


@pytest.mark.parametrize("table,row,ended", _LIVE)
def test_sqlite_a_live_row_alone_is_a_stop_and_is_ended(lite, table, row, ended):
    empty = {c: "" for c, m in P.REGISTRY[table].items() if m is not None}
    _put(lite, table, **{**empty, **row})
    work = next(w for w in P.WORK if w.table == table)
    code, lines = _run(lite, "census")
    assert code == P.EXIT_STOP and any(ln.startswith(work.label + " ") and ln.endswith(" 1") for ln in lines), lines
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_OK, lines
    after = dict(lite.raw.execute(f'SELECT * FROM public."{table}"').fetchone())
    assert {k: after[k] for k in ended} == ended


#: Rows where money may be moving. Nothing of them is written, a rail purchase's contact apart.
_MONEY = [
    ("a2a_rail_purchases", {"state": "paying"}),
    ("shop_pay_purchases", {"state": "completing", "terminal_at": None, "complete_started_at": "2026",
                            "store_checkout_id": "c", "pay_confirmed_at": "2026", "pay_checkout_fingerprint": "fp",
                            "pay_total_minor": 1, "pay_currency": "USD"}),
    ("a2a_rail_purchases", {"state": "opened", "pending_write": "token.create"}),
    ("a2a_rail_purchases", {"state": "quoting", "last_error_code": "money_result_seen"}),
    ("reap_agentic_purchases", {"state": "processing"}),
    ("reap_agentic_purchases", {"state": "processing", "checkout_dispatch_key": "k"}),
    ("reap_agentic_purchases", {"state": "quoting", "checkout_dispatch_key": "k"}),
    ("reap_agentic_purchases", {"state": "quoting", "reap_checkout_id": "c"}),
    ("reap_agentic_purchases", {"state": "resolving", "reap_order_id": "o"}),
    ("reap_agentic_purchases", {"state": "awaiting_approval"}),
    ("reap_agentic_purchases", {"state": "awaiting_approval", "dispatch_tracking_version": 1, "reap_checkout_id": "c"}),
    ("reap_agentic_purchases", {"state": "a_word_nobody_knows"}),
    # What the rail's own sweeps leave alone (db/reap_agentic_ledger.py): a 'quoting' row without version-1
    # tracking, and a row parked because its checkout may exist (services/reap_agentic_purchase.py).
    ("reap_agentic_purchases", {"state": "quoting", "dispatch_tracking_version": None}),
    ("reap_agentic_purchases", {"state": "quoting", "dispatch_tracking_version": 0}),
    ("reap_agentic_purchases", {"state": "quoting", "dispatch_tracking_version": 2}),
    ("reap_agentic_purchases", {"state": "quoting", "dispatch_tracking_version": 1,
                                "last_error_code": "checkout_dispatch_unresolved"}),
    ("reap_agentic_purchases", {"state": "quoting", "dispatch_tracking_version": 1,
                                "last_error_code": "checkout_created_hosted_url_refused"}),
    ("reap_agentic_purchases", {"state": "resolving", "last_error_code": "checkout_dispatch_unresolved"}),
    ("reap_agentic_purchases", {"state": "awaiting_approval", "dispatch_tracking_version": 2}),
    # Version-1 tracking, so that only the evidence itself holds them.
    ("reap_agentic_purchases", {"state": "quoting", "dispatch_tracking_version": 1, "checkout_dispatch_key": "k"}),
    ("reap_agentic_purchases", {"state": "quoting", "dispatch_tracking_version": 1, "reap_checkout_id": "c"}),
    ("reap_agentic_purchases", {"state": "quoting", "dispatch_tracking_version": 1, "reap_order_id": "o"}),
    ("reap_agentic_purchases", {"state": "awaiting_approval", "dispatch_tracking_version": 1,
                                "checkout_dispatch_key": "k"}),
    ("acp_checkout_sessions", {"status": "completing"}),
    ("acp_checkout_sessions", {"status": "ready_for_payment", "capture_attempt": "1"}),
    ("checkout_sessions", {"status": "in_progress"}),
    ("checkout_sessions", {"status": "ready_for_payment", "payment_token": "t"}),
    ("readiness_checkout_sessions", {"status": "checkout_created"}),
    ("agent_issued_cards", {"status": "issued"}), ("agent_issued_cards", {"status": "requested"}),
    ("orders", {"payment_status": "processing"}), ("orders", {"payment_status": "authorized"}),
    ("orders", {"payment_status": "pending", "payment_intent_id": "pi_1"}),
    ("orders", {"payment_status": None, "payment_intent_id": "pi_1"}),
    ("orders", {"payment_status": "a_word_nobody_knows"}),
    ("payments", {"status": "pending"}), ("payments", {"status": None}), ("payment_attempts", {"status": "PROCESSING"}),
    ("transactions", {"status": "pending"}), ("transactions", {"status": None}),
    ("ap2_transactions", {"status": "authorized"}), ("ap2_transactions", {"status": "captured"}),
    ("x402_transactions", {"status": "authorized"}), ("x402_transactions", {"status": "captured"}),
    ("stripe_events", {"status": "pending"}), ("stripe_events", {"status": "failed"}),
    ("webhook_events", {"status": "pending"}), ("webhook_events", {"status": "failed"}),
    ("refund_records", {"status": "pending"}), ("refund_retry_queue", {"retry_count": 1, "max_retries": 3}),
    ("refund_retry_queue", {"retry_count": None, "max_retries": 3}),
    ("after_sales_cases", {"status": "requested"}), ("after_sales_cases", {"status": "refund_pending"}),
    ("return_records", {"status": "open"}), ("dispute_records", {"status": "needs_response"}),
    ("service_bookings", {"deposit_payment_intent": "pi_1"}),
    ("shop_checkouts", {"outcome": "unknown_outcome", "completion_attempted_at": "2026"}),
    ("shop_checkouts", {"outcome": "a_word_nobody_knows", "completion_attempted_at": "2026"}),
    ("shop_checkouts", {"outcome": None, "completion_attempted_at": "2026"}),
    ("ucp_checkout_sessions", {"status": "in_progress"}), ("ucp_checkout_sessions", {"status": "ready_for_complete"}),
    ("ucp_checkout_sessions", {"status": "a_word_nobody_knows"}), ("ucp_checkout_sessions", {"status": None}),
]


def test_sqlite_every_hold_of_its_own_is_tried():
    assert {t for t, _ in _MONEY} == {t for t, hold in P.ROW_HOLDS.items() if hold.predicate}


_CONTACT = {"buyer_email", "shipping_address", "contact_purged_at", "updated_at"}


@pytest.mark.parametrize("table,row", _MONEY)
def test_sqlite_a_money_row_is_not_written_and_is_a_stop(lite, table, row):
    _put(lite, table, **row)
    _put(lite, table)  # and beside it one that is over, which is cleared
    rows = [dict(r) for r in lite.raw.execute(f'SELECT * FROM public."{table}" ORDER BY rowid')]
    code, lines = _run(lite, "scrub", "--apply")
    after = [dict(r) for r in lite.raw.execute(f'SELECT * FROM public."{table}" ORDER BY rowid')]
    assert code == P.EXIT_STOP
    rail = table in ("a2a_rail_purchases", "reap_agentic_purchases")
    assert {k for k in rows[0] if rows[0][k] != after[0][k]} <= (_CONTACT if rail else set())
    assert any(ln.startswith(f"HELD {table} rows in state") for ln in lines), lines
    assert BUYER not in str(after[1]), after[1]
    if rail:
        assert after[0]["buyer_email"] is None and after[0]["shipping_address"] is None


#: child, its row, the held parent and its row: the child is live and full of a buyer's data, and is not written.
#: A Shop Pay purchase whose complete was sent and whose end is not recorded (its ROW_HOLDS rule).
_SP_HELD = {"state": "completing", "terminal_at": None, "complete_started_at": "2026", "store_checkout_id": "c", "pay_confirmed_at": "2026",
            "pay_checkout_fingerprint": "fp", "pay_total_minor": 1, "pay_currency": "USD"}

_BELONGING = [
    ("acp_delegate_allowances", {"used": "0", "checkout_session_id": "s1"},
     "acp_checkout_sessions", {"id": "s1", "status": "completing"}),
    ("acp_delegate_allowances", {"used": "0", "checkout_session_id": "s1"},
     "checkout_sessions", {"id": "s1", "status": "in_progress"}),
    ("delegate_tokens", {"used": "0", "checkout_session_id": "s1"},
     "acp_checkout_sessions", {"id": "s1", "status": "completing"}),
    ("delegate_tokens", {"used": "0", "checkout_session_id": "s1"},
     "checkout_sessions", {"id": "s1", "status": "in_progress"}),
    ("merchant_order_sync_jobs", {"status": "pending", "order_id": "o1"},
     "orders", {"order_id": "o1", "payment_status": "processing"}),
    ("reviews_invitation_send_jobs", {"status": "pending", "order_id": "o1"},
     "orders", {"order_id": "o1", "payment_status": "processing"}),
    ("order_events", {"order_id": "o1"}, "orders", {"order_id": "o1", "payment_status": "processing"}),
    ("payments", {"status": "succeeded", "order_id": "o1"}, "orders", {"order_id": "o1", "payment_status": "processing"}),
    ("payment_attempts", {"status": "failed", "order_id": "o1"},
     "orders", {"order_id": "o1", "payment_status": "processing"}),
    ("webhook_outbox", {"status": "pending", "order_id": "o1"},
     "orders", {"order_id": "o1", "payment_status": "processing"}),
    ("webhook_outbox", {"status": "pending", "checkout_session_id": "s1"},
     "checkout_sessions", {"id": "s1", "status": "in_progress"}),
    ("webhook_outbox", {"status": "pending", "checkout_session_id": "s1"},
     "acp_checkout_sessions", {"id": "s1", "status": "completing"}),
    ("shop_account_links", {"status": "active", "link_id": "l1"}, "shop_checkouts",
     {"link_id": "l1", "outcome": "unknown_outcome", "completion_attempted_at": "2026"}),
    ("service_booking_notifications_outbox", {"status": "pending", "booking_id": "b1"},
     "service_bookings", {"booking_id": "b1", "deposit_payment_intent": "pi_1"}),
    ("refund_retry_queue", {"retry_count": 3, "max_retries": 3, "refund_id": "r1"},
     "refund_records", {"refund_id": "r1", "status": "pending"}),
    ("reap_agentic_enrollments", {"status": "active", "id": "e1", "buyer_ref": "b8"},
     "reap_agentic_purchases", {"state": "processing", "enrollment_id": "e1", "buyer_ref": "b9"}),
    ("reap_agentic_purchases", {"state": "quoting", "id": "p1", "dispatch_tracking_version": 1},
     "reap_checkout_dispatch_events", {"purchase_id": "p1"}),
    ("agent_purchases", {"rail": "reap", "rail_purchase_id": "p1"},
     "reap_agentic_purchases", {"id": "p1", "state": "processing"}),
    ("agent_purchases", {"rail": "a2a", "rail_purchase_id": "p1"}, "a2a_rail_purchases", {"id": "p1", "state": "paying"}),
    ("agent_purchases", {"rail": "shop_pay", "executor": "ucp_complete", "rail_purchase_id": "p1"},
     "shop_pay_purchases", {"id": "p1", **_SP_HELD}),
    ("agent_purchase_events", {"status": "pending", "purchase_id": "p1"}, "shop_pay_purchases", {"id": "p1", **_SP_HELD}),
    ("shop_pay_rail_stops", {"stop_id": "s1", "purchase_id": "p1"}, "shop_pay_purchases", {"id": "p1", **_SP_HELD}),
    ("buyer_identity_links", {"agent_id": "a1", "agent_user_ref_hash": "h1"},
     "shop_pay_purchases", {"agent_id": "a1", "agent_user_ref_hash": "h1", **_SP_HELD}),
    ("agent_purchase_events", {"status": "pending", "purchase_id": "p1"},
     "reap_agentic_purchases", {"id": "p1", "state": "processing"}),
    ("agent_purchase_events", {"status": "pending", "purchase_id": "p1"},
     "a2a_rail_purchases", {"id": "p1", "state": "paying"}),
    ("quotes", {"consumed_order_id": "o1"}, "orders", {"order_id": "o1", "payment_status": "processing"}),
    ("payments", {"status": "succeeded", "payment_intent_id": "i1"},
     "orders", {"payment_intent_id": "i1", "payment_status": "processing"}),
    ("orders", {"payment_intent_id": "i1", "payment_status": "paid"},
     "payments", {"payment_intent_id": "i1", "status": "pending"}),
    ("orders", {"payment_intent_id": "i1", "payment_status": "paid"},
     "dispute_records", {"payment_intent_id": "i1", "status": "needs_response"}),
    ("dispute_records", {"status": "won", "payment_intent_id": "i1"},
     "orders", {"payment_intent_id": "i1", "payment_status": "processing"}),
    ("dispute_records", {"status": "won", "payment_intent_id": "i1"},
     "payments", {"payment_intent_id": "i1", "status": "pending"}),
    ("payments", {"status": "succeeded", "payment_intent_id": "i1"},
     "dispute_records", {"payment_intent_id": "i1", "status": "needs_response"}),
    # The retry sends the refund's own reason to the payment provider (services/refund_service.py).
    ("refund_records", {"status": "failed", "refund_id": "r1"},
     "refund_retry_queue", {"refund_id": "r1", "retry_count": 1, "max_retries": 3}),
    ("commerce_interactions", {"refund_id": "r1"}, "refund_records", {"refund_id": "r1", "status": "pending"}),
    ("agent_card_auth_decisions", {"card_id": "k1"}, "agent_issued_cards", {"card_id": "k1", "status": "issued"}),
    ("reap_webhook_events", {"card_id": "k1"}, "agent_issued_cards", {"card_id": "k1", "status": "issued"}),
    # The rail finds the member by the hash (db/a2a_rail_ledger.py).
    ("a2a_rail_buyer_refs", {"member_id": "m1"}, "a2a_rail_purchases", {"member_id": "m1", "state": "paying"}),
    ("buyer_identity_links", {"agent_id": "a1", "agent_user_ref_hash": "h1"},
     "a2a_rail_purchases", {"agent_id": "a1", "agent_user_ref_hash": "h1", "state": "paying"}),
    ("buyer_identity_links", {"agent_id": "a1", "agent_user_ref_hash": "h1"},
     "reap_agentic_purchases", {"agent_id": "a1", "agent_user_ref_hash": "h1", "state": "processing", "buyer_ref": "b9"}),
    ("readiness_order_sync_events", {"checkout_id": "c1"},
     "readiness_checkout_sessions", {"checkout_id": "c1", "status": "checkout_created"}),
    # The rail finds the active enrollment by buyer_ref (services/reap_agentic_purchase.py).
    ("reap_agentic_enrollments", {"status": "active", "id": "e2", "buyer_ref": "b1"},
     "reap_agentic_purchases", {"state": "processing", "enrollment_id": "e9", "buyer_ref": "b1"}),
    ("partner_agent_merchant_blocks", {"purchase_id": "p1"}, "reap_agentic_purchases", {"id": "p1", "state": "processing"}),
    ("partner_agent_merchant_blocks", {"purchase_id": "p1"}, "a2a_rail_purchases", {"id": "p1", "state": "paying"}),
    ("a2a_shopify_link_evidence", {"purchase_id": "p1"}, "reap_agentic_purchases", {"id": "p1", "state": "processing"}),
    ("a2a_shopify_link_evidence", {"purchase_id": "p1"}, "a2a_rail_purchases", {"id": "p1", "state": "paying"}),
    ("agenpaz_order_outcomes", {"purchase_id": "p1"}, "reap_agentic_purchases", {"id": "p1", "state": "processing"}),
    ("agenpaz_order_outcomes", {"purchase_id": "p1"}, "a2a_rail_purchases", {"id": "p1", "state": "paying"}),
    ("seller_proof_orders", {"purchase_id": "p1"}, "reap_agentic_purchases", {"id": "p1", "state": "processing"}),
    ("seller_proof_orders", {"purchase_id": "p1"}, "a2a_rail_purchases", {"id": "p1", "state": "paying"}),
    ("ucp_order_webhook_deliveries", {"status": "pending", "checkout_id": "c1"},
     "ucp_checkout_sessions", {"id": "c1", "status": "in_progress"}),
]
_TOKENS = ("s1", "o1", "l1", "b1", "r1", "e1", "p1", "i1", "k1", "m1", "a1", "h1", "c1", "q1")


def _followed():
    """(the row's table, the held one's) for every way a link of _LINKS is followed from a table with a rule of its
    own. The order_id ones are tried in a test of their own."""
    out = set()
    for link in P._LINKS:
        if link.down and link.parent in P.ROW_HOLDS:
            out.add((link.child, link.parent))
        if link.up and link.child in P.ROW_HOLDS:
            out.add((link.parent, link.child))
    return out


def test_sqlite_every_way_a_link_is_followed_is_tried():
    tried = {(child, parent) for child, _, parent, _ in _BELONGING}
    by_order = {(link.child, "orders") for link in P.links() if link.parent == "orders" and link.columns == ("order_id",)}
    assert _followed() <= tried, _followed() - tried
    assert tried - _followed() <= by_order | {("reap_agentic_purchases", "reap_checkout_dispatch_events")}


@pytest.mark.parametrize("child,row,parent,held", _BELONGING)
def test_sqlite_a_row_that_belongs_to_a_held_one_is_not_written(lite, child, row, parent, held):
    _put(lite, child, **row)
    _put(lite, parent, **held)
    before = dict(lite.raw.execute(f'SELECT * FROM public."{child}"').fetchone())
    code, lines = _run(lite, "scrub", "--apply")
    after = dict(lite.raw.execute(f'SELECT * FROM public."{child}"').fetchone())
    assert code == P.EXIT_STOP, lines[-4:]
    changed = {k for k in before if before[k] != after[k]}
    assert changed <= (_CONTACT if child == "reap_agentic_purchases" else set()), changed
    assert any(ln.startswith(f"HELD {child} rows in state") for ln in lines), lines


@pytest.mark.parametrize("child,row,parent,held", _BELONGING)
def test_sqlite_the_same_row_beside_a_held_one_it_does_not_belong_to_is_ended(lite, child, row, parent, held):
    _put(lite, child, **row)
    other = {k: ("other" if v in _TOKENS else v) for k, v in held.items()}
    _put(lite, parent, **other)
    _run(lite, "scrub", "--apply")
    assert BUYER not in str([tuple(r) for r in lite.raw.execute(f'SELECT * FROM public."{child}"')])


def test_sqlite_a_chain_of_belonging_is_followed_to_its_end(lite):
    """The webhook of an event of a purchase whose rail row may be moving money."""
    _put(lite, "a2a_rail_purchases", id="ap_1", state="paying")
    _put(lite, "agent_purchases", id="pp_1", rail="a2a", rail_purchase_id="ap_1")
    _put(lite, "agent_purchase_events", event_id="ev_1", purchase_id="pp_1", status="pending")
    _put(lite, "agent_webhook_deliveries", event_id="ev_1", status="retrying", next_retry_at="2026")
    tables = ("agent_purchases", "agent_purchase_events", "agent_webhook_deliveries")
    before = {t: lite.snapshot()[t] for t in tables}
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_STOP
    assert {t: lite.snapshot()[t] for t in tables} == before
    for table in tables:
        assert any(ln.startswith(f"HELD {table} rows in state") for ln in lines), (table, lines)


def test_sqlite_a_hold_whose_answer_is_not_known_holds(lite):
    """NULL is neither held nor free: it must never fall between the two."""
    _put(lite, "x402_transactions", status=None)
    _put(lite, "orders", order_id="o1", payment_status=None, payment_intent_id="pi_1")
    _put(lite, "merchant_order_sync_jobs", status="pending", order_id="o1")
    before = lite.snapshot()
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_STOP and lite.snapshot() == before


def test_sqlite_a_parent_whose_answer_is_not_known_holds_its_children(lite):
    _put(lite, "reap_agentic_purchases", id="p1", state=None, enrollment_id="e1")
    _put(lite, "reap_agentic_enrollments", id="e1", status="active")
    before = lite.snapshot()["reap_agentic_enrollments"]
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_STOP and lite.snapshot()["reap_agentic_enrollments"] == before


def test_sqlite_a_dispatch_on_record_does_not_hold_a_purchase_that_is_over(lite):
    _put(lite, "reap_agentic_purchases", id="p1")
    lite.raw.execute("INSERT INTO public.reap_checkout_dispatch_events (purchase_id) VALUES ('p1')")
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_OK, lines
    assert BUYER not in str(lite.snapshot()["reap_agentic_purchases"])


def _schema_without(table, column):
    column_type = P.Column(False, "S", "text", False)
    schema = {t: {c: column_type for c in columns} for t, columns in P.REGISTRY.items() if "." not in t}
    del schema[table][column]
    return schema


def test_a_column_only_some_schemas_have_names_nothing_where_it_is_not():
    """checkout_intents.order_id is in staging's schema and not the repo's: where it is not, no intent names an
    order, so its link is not followed and nothing is missing."""
    for table, column in P.ONLY_IN_SOME:
        assert any(link.child == table and link.columns == (column,) and link not in P._LINKS for link in P.links())
        schema = _schema_without(table, column)
        assert P.missing_columns(schema) == []
        assert not [link for link in P.links_in(schema) if link.child == table and column in link.columns]
    assert len(P.links_in(_schema_without("checkout_intents", "agent_id"))) == len(P.links())


def test_any_other_column_a_link_reads_is_still_a_stop_when_this_database_lacks_it():
    """It may have been renamed: the rows would still name their parent, under a name no rule reads."""
    generic = next(link for link in P.links() if link not in P._LINKS and link.child == "payment_attempts")
    written = next(link for link in P._LINKS if link.child in P.REGISTRY and link.parent in P.REGISTRY)
    for link in (generic, written):
        assert (link.child, link.columns[0]) not in P.ONLY_IN_SOME
        assert link.child + "." + link.columns[0] in P.missing_columns(_schema_without(link.child, link.columns[0]))


def test_sqlite_a_database_without_a_column_only_some_have_is_clear_and_its_rows_are_cleared(lite):
    lite.raw.execute("ALTER TABLE public.checkout_intents DROP COLUMN order_id")
    _put(lite, "checkout_intents")
    code, lines = _run(lite, "census")
    assert not [ln for ln in lines if ln.startswith("UNREADABLE")], lines
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_OK, lines
    assert BUYER not in str(lite.snapshot()["checkout_intents"])


@pytest.mark.parametrize("ids,sql", [([], "FALSE"), (["(0,1)"], "CAST(ctid AS TEXT) IN ('(0,1)')"),
                                     (["2", "10"], "CAST(ctid AS TEXT) IN ('10', '2')")])
def test_held_rows_are_named_by_their_place(ids, sql):
    assert P.rows_sql(ids) == sql


@pytest.mark.parametrize("bad", ["1'", "(0,1) OR TRUE", "", "(0,1,2)", "x", "\u00b2", None])
def test_a_row_id_that_is_not_one_is_refused(bad):
    with pytest.raises(ValueError):
        P.rows_sql(["(0,1)", bad])


#: The tables with a rule of their own that also name an order, and a row of each that may be moving money.
_NAMES_AN_ORDER = [
    ("payments", {"status": "pending"}), ("payment_attempts", {"status": "processing"}),
    ("transactions", {"status": "pending"}), ("ap2_transactions", {"status": "authorized"}),
    ("x402_transactions", {"status": "authorized"}), ("refund_records", {"status": "pending"}),
    ("after_sales_cases", {"status": "requested"}), ("dispute_records", {"status": "needs_response"}),
    ("return_records", {"status": "open"}), ("webhook_events", {"status": "pending"}),
    ("acp_checkout_sessions", {"status": "completing", "capture_attempt": "1"}),
    ("checkout_sessions", {"status": "in_progress"}), ("readiness_checkout_sessions", {"status": "checkout_created"}),
    ("a2a_rail_purchases", {"state": "paying"}), ("ucp_checkout_sessions", {"status": "in_progress"}),
]


def test_sqlite_every_rule_that_names_an_order_is_tried():
    assert {t for t, _ in _NAMES_AN_ORDER} == {t for t in P.ROW_HOLDS if "order_id" in P.REGISTRY[t]} - {"orders"}


def _order_with_nothing_under_way(lite, order_id="o1"):
    """An order that on its own is free: 'pending', no payment intent."""
    _put(lite, "orders", order_id=order_id, payment_status="pending", payment_intent_id=None)


@pytest.mark.parametrize("table,row", _NAMES_AN_ORDER)
def test_sqlite_a_moving_row_holds_the_order_it_names_and_what_names_that_order(lite, table, row):
    """The reviewer's N12: the order a held payment, session or refund names lost its buyer, its items and its client
    secret, and its sync job was ended."""
    _order_with_nothing_under_way(lite)
    _put(lite, table, order_id="o1", **row)
    _put(lite, "merchant_order_sync_jobs", order_id="o1", status="pending")
    _put(lite, "reviews_invitation_shortlinks", order_id="o1")
    tables = ("orders", "merchant_order_sync_jobs", "reviews_invitation_shortlinks")
    before = {t: lite.snapshot()[t] for t in tables}
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_STOP and {t: lite.snapshot()[t] for t in tables} == before
    assert any(ln.startswith("HELD orders rows in state pending ") and P._PART_OF in ln for ln in lines), lines


def test_sqlite_the_same_order_beside_a_moving_row_of_another_order_is_cleared(lite):
    _order_with_nothing_under_way(lite)
    _put(lite, "payments", order_id="o2", status="pending")
    assert _run(lite, "scrub", "--apply")[0] == P.EXIT_STOP
    assert BUYER not in str(lite.snapshot()["orders"])


def test_sqlite_the_acp_window_is_held_whole(lite):
    """THE NORMAL CASE, not an edge: services/acp_checkout_session_service.py writes the order id on the session
    BEFORE the charge. In that window the order says 'pending' and has no intent, and the session is 'completing'."""
    _order_with_nothing_under_way(lite)
    _put(lite, "acp_checkout_sessions", id="s1", order_id="o1", status="completing", capture_attempt="1")
    _put(lite, "delegate_tokens", checkout_session_id="s1", used="0")
    _put(lite, "merchant_order_sync_jobs", order_id="o1", status="pending")
    _put(lite, "readiness_checkout_sessions", checkout_id="c1", order_id="o1", status="order_created")
    _put(lite, "readiness_order_sync_events", checkout_id="c1")
    _put(lite, "checkout_decisions", order_id="o1")
    _put(lite, "quotes", consumed_order_id="o1")
    tables = ("orders", "acp_checkout_sessions", "delegate_tokens", "merchant_order_sync_jobs",
              "readiness_checkout_sessions", "readiness_order_sync_events", "checkout_decisions", "quotes")
    before = {t: lite.snapshot()[t] for t in tables}
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_STOP and {t: lite.snapshot()[t] for t in tables} == before


def test_sqlite_a_held_order_holds_every_row_that_names_it(lite):
    _put(lite, "orders", order_id="o1", payment_status="processing")
    named = sorted({(link.child, link.columns) for link in P.links() if link.parent == "orders"
                    and link.columns in (("order_id",), ("consumed_order_id",))})
    assert len(named) > 30
    for table, columns in named:
        _put(lite, table, **{c: "o1" for c in columns})
    before = lite.snapshot()
    code, lines = _run(lite, "scrub", "--apply")
    after = lite.snapshot()
    assert code == P.EXIT_STOP
    for table, _ in named:
        if table in P.RAIL_TABLES:
            continue  # its contact is cleared all the same: tried with the money rows
        assert after[table] == before[table], table
        assert any(ln.startswith(f"HELD {table} rows in state") for ln in lines), (table, lines)


@pytest.mark.parametrize("other", ["ord_0002", "ord_00011", "ord_000", "ORD_0001", "ord_0001 "])
def test_sqlite_a_link_is_the_whole_key(lite, other):
    """A key that shares a beginning with a held one, or differs only in case or a space, names another row."""
    _put(lite, "orders", order_id="ord_0001", payment_status="processing")
    _put(lite, "merchant_order_sync_jobs", order_id=other, status="pending")
    _run(lite, "scrub", "--apply")
    row = dict(lite.raw.execute("SELECT * FROM public.merchant_order_sync_jobs").fetchone())
    assert row["status"] == "failed" and BUYER not in str(row), row


def test_sqlite_an_empty_key_names_nothing(lite):
    _put(lite, "orders", order_id="", payment_status="processing")
    _put(lite, "merchant_order_sync_jobs", order_id="", status="pending")
    _run(lite, "scrub", "--apply")
    assert lite.raw.execute("SELECT status FROM public.merchant_order_sync_jobs").fetchone()[0] == "failed"


def test_sqlite_a_cycle_of_links_ends_and_holds_all_of_it(lite):
    """The order and its payment name each other twice (order id, payment intent), the dispute names both, the
    refund names the order and the retry names the refund: every link is followed both ways, and it ends."""
    _put(lite, "orders", order_id="o1", payment_status="paid", payment_intent_id="i1")
    _put(lite, "payments", order_id="o1", payment_intent_id="i1", status="succeeded")
    _put(lite, "payments", order_id="o1", payment_intent_id="i2", status="succeeded")
    _put(lite, "dispute_records", order_id="o1", payment_intent_id="i2", status="won")
    _put(lite, "refund_records", order_id="o1", refund_id="r1", status="completed")
    _put(lite, "refund_retry_queue", refund_id="r1", retry_count=1, max_retries=3)
    _put(lite, "merchant_order_sync_jobs", order_id="o1", status="pending")
    reads = []
    fetch = lite.fetch

    async def count(sql, *args):
        reads.append(sql)
        return await fetch(sql, *args)

    lite.fetch = count
    tables = ("orders", "payments", "dispute_records", "refund_records", "refund_retry_queue",
              "merchant_order_sync_jobs")
    before = {t: lite.snapshot()[t] for t in tables}
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_STOP and {t: lite.snapshot()[t] for t in tables} == before
    steps = [sql for sql in reads if " p__ ON " in sql]
    assert steps and len(steps) < 400, len(steps)


def test_sqlite_a_row_that_names_a_table_this_database_lacks_is_held(lite):
    lite.raw.execute("DROP TABLE public.service_bookings")
    _put(lite, "service_booking_notifications_outbox", booking_id="b1", status="pending")
    _put(lite, "service_booking_notifications_outbox", booking_id=None, status="pending")
    code, lines = _run(lite, "scrub", "--apply")
    rows = [dict(r) for r in lite.raw.execute("SELECT * FROM public.service_booking_notifications_outbox ORDER BY rowid")]
    assert code == P.EXIT_STOP and rows[0]["status"] == "pending" and BUYER in str(rows[0])
    assert rows[1]["status"] == "failed" and BUYER not in str(rows[1])
    assert any(ln.startswith("HELD service_booking_notifications_outbox rows in state") and P._NO_PARENT in ln
               for ln in lines), lines


#: The words that end a row of these tables, and so free it. Any other word holds it.
_OVER = {
    "after_sales_cases": ["closed", "completed", "refunded", "rejected", "cancelled", "canceled", "CLOSED"],
    "dispute_records": ["won", "lost", "closed", "Won"],
    "readiness_checkout_sessions": ["order_created", "state_synced", "canceled", "cancelled", "expired", "failed"],
    "return_records": ["closed", "cancelled", "canceled"],
    "stripe_events": ["processed", "ignored"], "webhook_events": ["processed", "ignored"],
}


@pytest.mark.parametrize("table,word", [(t, w) for t, words in _OVER.items() for w in words])
def test_sqlite_a_row_whose_word_ends_it_is_cleared(lite, table, word):
    _put(lite, table, status=word)
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_OK and BUYER not in str(lite.snapshot()[table]), lines


@pytest.mark.parametrize("table", sorted(_OVER))
def test_sqlite_a_word_that_does_not_end_it_holds_it(lite, table):
    _put(lite, table, status="closed_maybe")
    assert _run(lite, "scrub", "--apply")[0] == P.EXIT_STOP


@pytest.mark.parametrize("buyer_email,shipping_address", [("a", None), (None, "b"), ("a", "b")])
@pytest.mark.parametrize("table,state", [("a2a_rail_purchases", "paying"), ("reap_agentic_purchases", "processing")])
def test_sqlite_either_half_of_a_held_purchases_contact_is_cleared(lite, table, state, buyer_email, shipping_address):
    _put(lite, table, state=state, buyer_email=buyer_email, shipping_address=shipping_address)
    _run(lite, "scrub", "--apply")
    row = dict(lite.raw.execute(f"SELECT * FROM public.{table}").fetchone())
    assert (row["buyer_email"], row["shipping_address"]) == (None, None) and row["contact_purged_at"]


@pytest.mark.parametrize("child,row,parent,held", [
    ("delegate_tokens", {"used": "0"}, None, None), ("shop_account_links", {"status": "active"}, None, None)])
def test_sqlite_a_live_row_full_of_data_is_written_by_one_update(lite, child, row, parent, held):
    """Two UPDATEs of one row in one transaction make Postgres check its foreign key again."""
    plan = P.plan_table(child, P.REGISTRY[child], asyncio.run(P.live_schema(lite)))
    _put(lite, child, **row)
    lite.raw.execute("CREATE TEMP TABLE seen (n int)")
    seen = []
    execute = lite.execute

    async def watch(sql, *args):
        if f'public."{child}"' in sql and sql.startswith("UPDATE"):
            seen.append(sql)
        return await execute(sql, *args)

    lite.execute = watch
    code, lines = _run(lite, "scrub", "--apply")
    assert seen == [plan.update] and code == P.EXIT_OK, lines


def test_no_table_but_a_rails_is_updated_by_more_than_one_statement():
    for what, table, sql, _ in P.RAIL_STATEMENTS:
        assert table in P.RAIL_TABLES and sql.startswith(f"UPDATE public.{table} "), what


@pytest.mark.parametrize("row", [{"payment_status": "unpaid"}, {"payment_status": "pending"}, {"payment_status": None},
                                 {"payment_status": "PAID", "payment_intent_id": "pi_1"}])
def test_sqlite_an_order_with_no_payment_under_way_is_cleared(lite, row):
    _put(lite, "orders", **row)
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_OK, lines


def test_sqlite_a_live_row_with_no_error_code_and_no_buyer_data_is_live(lite):
    _put(lite, "a2a_rail_purchases", state="opened", last_error_code=None, **{
        c: "" if c in ("agent_user_ref_hash", "checkout_url") else None
        for c, m in P.REGISTRY["a2a_rail_purchases"].items() if m is not None})
    code, lines = _run(lite, "census")
    assert code == P.EXIT_STOP and "live a2a purchase opened 1" in lines, lines


@pytest.mark.parametrize("kinds,buyer", [
    (["customer"], True), ([], True), (["customer", "employee"], True), (["something_new"], True),
    (["employee"], False), (["merchant", "agent"], False),
    # A membership of no known kind is not known to be staff's.
    (["employee", None], True), ([None], True),
])
def test_sqlite_a_shared_login_table_is_cleared_for_buyers_only(lite, kinds, buyer):
    for table in ("auth_identities", "auth_credentials", "auth_identity_events"):
        _put(lite, table, identity_id="i1")
    for kind in kinds:
        lite.raw.execute("INSERT INTO public.auth_memberships (identity_id, membership_type) VALUES ('i1', ?)", (kind,))
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_OK, lines
    for table in ("auth_identities", "auth_credentials", "auth_identity_events"):
        assert (BUYER in str(lite.snapshot()[table])) != buyer, table


@pytest.mark.parametrize("table,column,staff,buyers", [
    ("users", "role", ["admin", "super_admin", "employee", "outsourced", "merchant", "agent"], ["customer", None, "x"]),
    ("password_reset_tokens", "portal", ["employee", "merchant", "agent"], ["customer", None, "x"]),
])
def test_sqlite_a_shared_staff_table_is_cleared_for_buyers_only(lite, table, column, staff, buyers):
    for value in staff + buyers:
        _put(lite, table, **{column: value})
    assert _run(lite, "scrub", "--apply")[0] == P.EXIT_OK
    rows = [dict(r) for r in lite.raw.execute(f"SELECT * FROM public.{table}")]
    assert {r[column] for r in rows if BUYER in str(r)} == set(staff)


@pytest.mark.parametrize("portal,ended", [("employee", False), ("merchant", False), ("agent", False),
                                          ("customer", True), (None, True)])
def test_sqlite_a_staff_password_reset_is_not_ended(lite, portal, ended):
    _put(lite, "password_reset_tokens", portal=portal, used="0")
    before = lite.snapshot()["password_reset_tokens"]
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_OK, lines
    assert (lite.snapshot()["password_reset_tokens"] != before) == ended


def test_sqlite_a_failed_statement_rolls_back(lite):
    for table in ("orders", "surface_click_events"):
        _put(lite, table)
    lite.raw.execute("CREATE TRIGGER public.refuse BEFORE UPDATE ON surface_click_events "
                     "BEGIN SELECT RAISE(ABORT, 'BUYERSECRET in the text'); END")
    before = lite.snapshot()
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_ABORT
    assert lines[-1] == "ABORT: table surface_click_events failed (IntegrityError); nothing was written"
    assert lite.snapshot() == before


def test_every_table_a_hold_reads_is_locked_against_writers():
    """The held rows are found once, under the locks, and named by their place: a write to any table the closure
    reads would move a row, or add one that should hold another."""
    schema = {t: {} for t in P.REGISTRY}
    exclusive = next(s for s in P.lock_statements(schema, []) if s.endswith("SHARE ROW EXCLUSIVE MODE"))
    for table in P.held_tables(schema) + ["reap_checkout_dispatch_events"]:
        assert f'ONLY public."{table}"' in exclusive, table


def test_sqlite_with_no_dispatch_journal_a_live_reap_purchase_is_held(lite):
    """Nothing then proves there was no dispatch: a purchase that is not over is held, one that is over is not."""
    lite.raw.execute("DROP TABLE public.reap_checkout_dispatch_events")
    _put(lite, "reap_agentic_purchases", state="quoting", dispatch_tracking_version=1)
    _put(lite, "reap_agentic_purchases", state="completed")
    code, lines = _run(lite, "scrub", "--apply")
    rows = [dict(r) for r in lite.raw.execute("SELECT * FROM public.reap_agentic_purchases ORDER BY rowid")]
    assert code == P.EXIT_STOP and rows[0]["state"] == "quoting" and rows[0]["hosted_url"], lines
    assert BUYER not in str(rows[1])


def test_sqlite_the_census_counts_a_held_row_as_held_only(lite):
    """A held order's email is HELD, not buyer data to clear; its sync job is HELD, not live work to end."""
    _put(lite, "orders", order_id="o1", payment_status="processing")
    _put(lite, "merchant_order_sync_jobs", order_id="o1", status="pending")
    _put(lite, "orders", order_id="o2", payment_status="paid")
    code, lines = _run(lite, "census")
    assert code == P.EXIT_STOP
    assert "buyer data orders.customer_email 1 contact" in lines, lines
    assert any(ln.startswith("HELD orders.customer_email 1 contact:") for ln in lines), lines
    assert not any(ln.startswith("order sync job ") for ln in lines), lines
    assert any(ln.startswith("HELD merchant_order_sync_jobs rows in state pending 1 ") for ln in lines), lines


def test_sqlite_a_held_orders_claimed_quote_is_held(lite):
    """The claim is written before the order, and the quote is consumed later, in the background, if at all."""
    _put(lite, "orders", order_id="o1", payment_status="processing")
    _put(lite, "order_quote_claims", order_id="o1", quote_id="q1")
    _put(lite, "quotes", quote_id="q1", consumed_order_id=None)
    before = lite.snapshot()["quotes"]
    assert _run(lite, "scrub", "--apply")[0] == P.EXIT_STOP and lite.snapshot()["quotes"] == before


def test_sqlite_a_session_only_the_outbox_ties_to_a_held_order_is_held(lite):
    _put(lite, "orders", order_id="o1", payment_status="processing")
    _put(lite, "webhook_outbox", order_id="o1", checkout_session_id="s1", status="completed")
    _put(lite, "acp_checkout_sessions", id="s1", order_id=None, status="ready_for_payment")
    _put(lite, "delegate_tokens", checkout_session_id="s1", used="0")
    tables = ("webhook_outbox", "acp_checkout_sessions", "delegate_tokens")
    before = {t: lite.snapshot()[t] for t in tables}
    assert _run(lite, "scrub", "--apply")[0] == P.EXIT_STOP
    assert {t: lite.snapshot()[t] for t in tables} == before


@pytest.mark.parametrize("step_rows", [1, 100000])
def test_sqlite_every_row_a_step_adds_is_followed(lite, monkeypatch, step_rows):
    """Two rows of one table, added in the same step, each lead somewhere else: both ways are followed, in one read
    or in one read a row."""
    monkeypatch.setattr(P, "_STEP_ROWS", step_rows)
    for n in ("1", "2"):
        _put(lite, "payments", order_id="o" + n, status="pending")
        _order_with_nothing_under_way(lite, "o" + n)
        _put(lite, "merchant_order_sync_jobs", order_id="o" + n, status="pending")
    tables = ("orders", "merchant_order_sync_jobs")
    before = {t: lite.snapshot()[t] for t in tables}
    assert _run(lite, "scrub", "--apply")[0] == P.EXIT_STOP
    assert {t: lite.snapshot()[t] for t in tables} == before


def test_sqlite_a_link_of_two_columns_needs_both(lite):
    """The same agent with another buyer's hash is another buyer."""
    _put(lite, "a2a_rail_purchases", agent_id="a1", agent_user_ref_hash="h1", state="paying")
    _put(lite, "buyer_identity_links", agent_id="a1", agent_user_ref_hash="h1")
    _put(lite, "buyer_identity_links", agent_id="a1", agent_user_ref_hash="h2")
    _put(lite, "buyer_identity_links", agent_id="a2", agent_user_ref_hash="h1")
    _run(lite, "scrub", "--apply")
    rows = [dict(r) for r in lite.raw.execute("SELECT * FROM public.buyer_identity_links ORDER BY rowid")]
    assert [r["agent_user_ref_hash"] for r in rows][:1] == ["h1"], rows
    assert rows[1]["agent_user_ref_hash"] != "h2" and rows[2]["agent_user_ref_hash"] != "h1", rows


@pytest.mark.parametrize("table,column", [("payment_attempts", "order_id"), ("payments", "status"),
                                          ("mandates", "revoked_at")])
def test_sqlite_a_column_a_rule_reads_and_the_database_lacks_is_named(lite, table, column):
    """A link's column, a hold's own column, a live-row rule's column."""
    lite.raw.execute(f"ALTER TABLE public.{table} DROP COLUMN {column}")
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_ABORT or code == P.EXIT_STOP
    assert any(ln.startswith(f"UNREADABLE column {table}.{column}:") for ln in lines), lines
    assert any("nothing was written" in ln for ln in lines), lines


def test_a_word_in_quotes_is_not_a_column():
    assert P.named_columns("orders", "payment_status = 'customer_email' OR status IN ('x', 'tracking_number')") == [
        "payment_status", "status"]


@pytest.mark.parametrize("channel", ["password", "portal", "pwset", None, "a_new_channel"])
def test_sqlite_a_counted_guess_is_not_ended_and_its_contact_is_cleared(lite, channel):
    """The table also counts password guesses (services/signin_attempt_limit.py): only a code is ended. A buyer's email
    and address are cleared on every row, whatever its channel."""
    _put(lite, "shop_login_otps", channel=channel, consumed_at=None)
    code, lines = _run(lite, "scrub", "--apply")
    assert code == P.EXIT_OK, lines
    row = dict(lite.raw.execute("SELECT * FROM public.shop_login_otps").fetchone())
    assert row["consumed_at"] is None and row["channel"] == channel, row
    assert BUYER not in str(row), row
    assert not any(ln.startswith("open shopper login code") for ln in lines), lines
