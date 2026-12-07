ALTER TABLE search_impressions ADD COLUMN IF NOT EXISTS ranking_features jsonb;

CREATE TABLE IF NOT EXISTS ranker_versions (
    version text PRIMARY KEY,
    weights jsonb NOT NULL,
    evaluation jsonb NOT NULL,
    trained_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    activated_at timestamptz
);

CREATE UNIQUE INDEX IF NOT EXISTS ranker_single_active_idx
    ON ranker_versions ((activated_at IS NOT NULL)) WHERE activated_at IS NOT NULL;

ALTER TABLE search_results
    ADD COLUMN IF NOT EXISTS ranker_version text REFERENCES ranker_versions (version);
