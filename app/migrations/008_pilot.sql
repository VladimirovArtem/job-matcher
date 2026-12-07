CREATE TABLE IF NOT EXISTS pilot_invites (
    token_hash text PRIMARY KEY,
    session_id uuid UNIQUE,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    redeemed_at timestamptz,
    revoked_at timestamptz,
    CHECK ((session_id IS NULL) = (redeemed_at IS NULL))
);

ALTER TABLE pilot_invites ADD COLUMN IF NOT EXISTS verification_only boolean NOT NULL DEFAULT false;
