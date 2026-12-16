"""Renew paired cart proofs for unchanged US example variants only, inside a sandbox import.

The source is the catalog writer's complete pair. The sandbox does not crawl a merchant,
infer availability, update product data or mint a new observation time. No changes to a
seed outside the two proof paths, even for an equivalent JSON representation.
"""
import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os

from jobs import sandbox_catalog_copy as copy
from jobs.sandbox_catalog_copy import CopyRefused
from services.shopify_variant_identity import verified_cart_variant_id, verified_selected_cart_variant_id


def _same_fields(left, right):
    # Distinguish JSON booleans from numbers even when Python would consider them equal.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def _validate(row, pair, now):
    proof, selected = pair
    seed = json.loads(row["seed_data"])
    snapshot = seed["snapshot"]
    vid = proof["variant_id"]
    if (not isinstance(selected, dict) or not isinstance(vid, str) or not vid.isascii() or not vid.isdigit()
            or proof.get("scope") != "named_variant" or set(selected) != {vid}
            or not _same_fields(selected[vid], {**proof, "scope": "buyer_selected_variant"})
            or proof.get("currency") != "USD" or type(proof.get("price_minor")) is not int
            or proof.get("price_source") not in ("products_js_v1", "products_json_v1")
            or proof["price_minor"] <= 0 or proof.get("available") is not True):
        raise CopyRefused("expected exactly one priced, available named variant and its matching selector")
    previous = snapshot["shopify_cart_proof"]
    prior_selected = snapshot["shopify_cart_variant_proofs"]
    if set(prior_selected) != {vid}:
        raise CopyRefused("selector set changed")
    # Only accept an exact re-observation. In particular, never make a selector fresh
    # by borrowing a named proof's timestamp (both must be present in the source).
    stamp = datetime.fromisoformat(proof["checked_at"])
    if stamp.tzinfo is None or not timedelta(0) <= now - stamp <= timedelta(hours=48):
        raise CopyRefused("source observation must be within the last 48 hours")
    for old, new in ((previous, proof), (prior_selected[vid], selected[vid])):
        if (datetime.fromisoformat(old["checked_at"]) > stamp
                or not _same_fields({**old, "checked_at": new["checked_at"]}, new)):
            raise CopyRefused("proof changed or would move backwards")
    snapshot["shopify_cart_proof"] = proof
    snapshot["shopify_cart_variant_proofs"] = selected
    params = dict(product_urls=[row["canonical_url"] or row["destination_url"]],
                  shop_domain=row["domain"], catalog_variant_id=vid, now=now)
    for verify in (verified_cart_variant_id, verified_selected_cart_variant_id):
        match = verify(seed, **params)
        if not match or match.variant_id != vid:
            raise CopyRefused("checkout verifier rejected source evidence")
    return previous != proof or prior_selected != selected


async def refresh(conn, pairs, *, apply=False, schema="public"):
    """All or nothing. Caller supplies already verified source observations and sandbox connection."""
    if not 1 <= len(pairs) <= 20:
        raise CopyRefused("expected 1 to 20 examples")
    changed = 0
    async with conn.transaction(readonly=not apply):
        await conn.execute("SET LOCAL lock_timeout = '2s'")
        await conn.execute("SET LOCAL statement_timeout = '15s'")
        now = await conn.fetchval("SELECT now()")
        # Use the same predicate on both runs. Only the apply transaction locks the rows.
        # Market comes from the eligibility and offer records. A seed partition has no geographic meaning.
        target = copy._q(schema)
        query = f"""
            SELECT e.domain, e.canonical_url, e.destination_url, e.seed_data::text AS seed_data
            FROM {target}.external_product_seeds e
            JOIN {target}.tierb_cart_link_eligibility t ON t.shop_domain=e.domain AND t.market='US'
            WHERE e.id=$1 AND e.status='active' AND t.verdict='ELIGIBLE'
              AND t.checked_at BETWEEN now()-interval '30 days' AND now()
              AND EXISTS (
                  SELECT 1 FROM {target}.catalog_products p
                  JOIN {target}.catalog_skus k ON k.product_key=p.product_key
                  JOIN {target}.catalog_offers o ON o.sku_key=k.sku_key AND o.product_key=p.product_key
                  WHERE p.source_ref=e.id AND p.source_domain=e.domain AND p.product_key=e.attached_product_key
                    AND lower(p.platform)='external_seed' AND p.source_system='external_product_seeds_mirror_v1'
                    AND p.suppressed_at IS NULL AND p.suppression_reason IS NULL
                    AND k.suppressed_at IS NULL AND k.suppression_reason IS NULL
                    AND k.source_variant_id IN ($2::text, 'gid://shopify/ProductVariant/' || $2,
                         substring(p.product_key from '::(ext_[a-z0-9]+)$') || ':' || $2)
                    AND o.suppressed_at IS NULL AND o.suppression_reason IS NULL
                    AND o.market=t.market AND o.availability='in_stock' AND o.currency='USD'
                    AND COALESCE(o.merchant_effective_price, o.list_price)*100=$3::bigint
              )
        """
        if apply:
            query += " FOR UPDATE OF e FOR SHARE OF t"
        for seed_id, pair in sorted(pairs.items()):
            args = (seed_id, pair[0].get('variant_id'), pair[0].get('price_minor'))
            row = await conn.fetchrow(query, *args)
            if not row:
                raise CopyRefused("example is not active at an eligible US store")
            try:
                change = _validate(row, pair, now)
            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                raise CopyRefused("malformed proof or snapshot") from exc
            if not change:
                continue
            changed += 1
            if apply:
                status = await conn.execute("""
                    UPDATE %s.external_product_seeds
                    SET seed_data=jsonb_set(jsonb_set(seed_data, '{snapshot,shopify_cart_proof}',
                        $2::jsonb, false), '{snapshot,shopify_cart_variant_proofs}', $3::jsonb, false)
                    WHERE id=$1 AND seed_data=$4::jsonb
                """ % copy._q(schema), seed_id, json.dumps(pair[0]), json.dumps(pair[1]), row["seed_data"])
                if status != "UPDATE 1":
                    raise CopyRefused("seed changed during the refresh")
                updated = await conn.fetchrow(query, *args)
                if not updated or _validate(updated, pair, now):
                    raise CopyRefused("proof did not survive storage")
    return {"checked": len(pairs), "changed" if apply else "would_change": changed}


async def read_pairs(store, stamp, ids, *, specs=copy.CATALOG_TABLES):
    """Read only the requested examples from a pinned, verified catalog drop."""
    if not copy._STAMP_RE.fullmatch(stamp) or not 1 <= len(ids) <= 20 or len(set(ids)) != len(ids):
        raise CopyRefused("expected one UTC stamp and 1 to 20 distinct seeds")
    name = "external_product_seeds"
    manifest = json.loads(store.get(f"{stamp}/{copy.MANIFEST_NAME}"))
    copy.validate_manifest(manifest, specs)
    entry = next(e for e in manifest["tables"] if e["name"] == name)
    columns = entry["columns"]
    required = {"id", "status", "domain", "canonical_url", "destination_url", "seed_data"}
    if (manifest.get("stamp") != stamp or entry["file"] != f"{stamp}/{name}.csv.gz"
            or not required.issubset(columns) or len(set(columns)) != len(columns)):
        raise CopyRefused("invalid seed entry")
    generation = store.generation(entry["file"])
    await asyncio.to_thread(copy._check_file, store, entry, generation)
    split = copy.RecordSplitter(name)
    reader = copy._TableScrub(name, columns)
    index = columns.index("id")
    pairs = {}
    # Always exhaust the stream to verify the second digest, even after the last match.
    async for block in copy._load_stream(store, entry, generation):
        for cells in reader._rows(split.feed(block).decode("utf-8")):
            key = cells[index]
            if key not in ids:
                continue
            row = dict(zip(columns, cells))
            if key in pairs or row["status"] != "active":
                raise CopyRefused("duplicate or inactive source example")
            try:
                snapshot = json.loads(row["seed_data"])["snapshot"]
                pair = snapshot["shopify_cart_proof"], snapshot["shopify_cart_variant_proofs"]
                _validate(row, pair, datetime.now(timezone.utc))
            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                raise CopyRefused("malformed source example") from exc
            pairs[key] = pair
    split.finish()
    if len(pairs) != len(ids):
        raise CopyRefused("export does not contain every requested example")
    return pairs


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stamp", required=True)
    parser.add_argument("--seed-id", action="append", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    copy.check_import_environment(os.environ)
    pairs = await read_pairs(copy._store_from_env(os.environ), args.stamp, args.seed_id)
    conn = await copy._connect(os.environ)
    try:
        print("sandbox proofs", await refresh(conn, pairs, apply=args.apply))
    finally:
        await conn.close()


if __name__ == "__main__":
    copy._quiet_http_logs()
    asyncio.run(main())
