SELECT line FROM (
  SELECT 0 AS part, '' AS k, 'PG_A2A_NONTERMINAL_TOTAL n=' || COUNT(*)::text AS line
    FROM public.a2a_rail_purchases WHERE state NOT IN ('completed', 'failed', 'refused', 'expired')
  UNION ALL
  SELECT 1 AS part, state::text AS k, 'PG_A2A_NONTERMINAL state=' || state::text || ' n=' || COUNT(*)::text AS line
    FROM public.a2a_rail_purchases WHERE state NOT IN ('completed', 'failed', 'refused', 'expired')
   GROUP BY state
  UNION ALL
  SELECT 2 AS part, '' AS k, 'PG_A2A_ORPHAN_TOKENS n=' || COUNT(*)::text AS line
    FROM public.a2a_rail_purchases
   WHERE state IN ('failed', 'refused', 'expired') AND payment_token_id IS NOT NULL
     AND terminal_at > clock_timestamp() - INTERVAL '31 days'
  UNION ALL
  SELECT 3 AS part, '' AS k, 'PG_REAP_NONTERMINAL_TOTAL n=' || COUNT(*)::text AS line
    FROM public.reap_agentic_purchases WHERE state NOT IN ('completed', 'failed', 'refused', 'expired')
  UNION ALL
  SELECT 4 AS part, state::text AS k, 'PG_REAP_NONTERMINAL state=' || state::text || ' n=' || COUNT(*)::text AS line
    FROM public.reap_agentic_purchases WHERE state NOT IN ('completed', 'failed', 'refused', 'expired')
   GROUP BY state
) x
ORDER BY part, k
