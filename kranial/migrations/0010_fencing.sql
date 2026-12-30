-- Kranial fencing tokens — schema v10 (T-KRANIAL-V10-IMPLEMENT).
-- Forward-only, applied by migrate() after v9. Idempotent by the
-- user_version guard in migrate().
--
-- fence: per-ticket monotonic token issued at claim. 0 = pre-v10 legacy
-- lease (no fence issued yet; writes without --fence still accepted).
-- >0 = fenced: every checkpoint/evidence/gate/close write must present
-- the active lease's fence exactly. Heartbeat preserves the fence;
-- release/handover/reclaim never resets it. ticket.fence_high_water is
-- the next-token source: incremented under BEGIN IMMEDIATE in claim,
-- so two concurrent claims cannot issue the same token. High-water
-- never resets across release, close, or versioned re-attempts.

PRAGMA foreign_keys = ON;

ALTER TABLE ticket ADD COLUMN fence_high_water INTEGER NOT NULL DEFAULT 0;
ALTER TABLE lease ADD COLUMN fence INTEGER NOT NULL DEFAULT 0;
ALTER TABLE checkpoint ADD COLUMN fence INTEGER NOT NULL DEFAULT 0;
ALTER TABLE evidence ADD COLUMN fence INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ticket_gate ADD COLUMN fence INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_checkpoint_fence
    ON checkpoint (ticket_id, fence DESC);
CREATE INDEX IF NOT EXISTS idx_lease_fence ON lease (ticket_id, fence DESC);

PRAGMA user_version = 10;
