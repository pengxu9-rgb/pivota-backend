-- Reverses 305. DESTROYS every request-judge membership and its undo history (the reverted rows, the
-- cannot-links they hold). Nothing recreates the table at the next start (it has no startup heal):
-- after this every lane-intake write is a no-op and every pointer read answers no pointers until 305
-- is applied again. No other table is touched.
DROP INDEX IF EXISTS idx_identity_lane_memberships_active_anchor;
DROP INDEX IF EXISTS idx_identity_lane_memberships_reverted_anchor;
DROP TABLE IF EXISTS identity_lane_memberships;
