ALTER TABLE vacancies
    ADD COLUMN IF NOT EXISTS last_seen_at timestamptz,
    ADD COLUMN IF NOT EXISTS unavailable_at timestamptz;

CREATE TABLE IF NOT EXISTS catalog_sync_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    status text NOT NULL CHECK (status IN ('running', 'success', 'failed')),
    error_code text,
    scanned integer NOT NULL DEFAULT 0,
    imported integer NOT NULL DEFAULT 0,
    checked integer NOT NULL DEFAULT 0,
    unavailable integer NOT NULL DEFAULT 0,
    CHECK ((status = 'running') = (finished_at IS NULL))
);

CREATE INDEX IF NOT EXISTS catalog_sync_runs_source_idx ON catalog_sync_runs (source, id DESC);
