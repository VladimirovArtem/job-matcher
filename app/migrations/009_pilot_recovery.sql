ALTER TABLE pilot_invites
    ADD COLUMN IF NOT EXISTS recovery_token_hash text,
    ADD COLUMN IF NOT EXISTS recovery_expires_at timestamptz;

CREATE UNIQUE INDEX IF NOT EXISTS pilot_invites_recovery_token_idx
    ON pilot_invites (recovery_token_hash)
    WHERE recovery_token_hash IS NOT NULL;
