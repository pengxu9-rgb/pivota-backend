-- Reverses 305. DESTROYS every request-judge membership and its undo history (the reverted rows, the
-- cannot-links they hold). No other table is touched.
-- IT LEAVES THE LEDGER ROW: `startup_sql_migrations` still lists 305 as applied, so a non-production
-- boot does NOT rebuild the table; delete that row (or apply 305 by hand) to build it again. Production
-- applies 305 by hand in any case (no startup heal). Until the table exists again, every lane-intake
-- write is a no-op (`store_error`) and lane-pointers answers 503.
DROP INDEX IF EXISTS idx_identity_lane_memberships_active_anchor;
DROP INDEX IF EXISTS idx_identity_lane_memberships_reverted_anchor;
DROP TABLE IF EXISTS identity_lane_memberships;
