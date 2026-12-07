ALTER TABLE vacancy_preferences
    ADD COLUMN IF NOT EXISTS application_stage text NOT NULL DEFAULT 'saved'
        CHECK (application_stage IN ('saved', 'applied', 'interview'));

CREATE TABLE IF NOT EXISTS application_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id uuid NOT NULL,
    source text NOT NULL,
    external_id text NOT NULL,
    stage text NOT NULL CHECK (stage IN ('saved', 'applied', 'interview')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (source, external_id) REFERENCES vacancies (source, external_id)
);

CREATE INDEX IF NOT EXISTS application_events_session_idx ON application_events (session_id, created_at);

CREATE TABLE IF NOT EXISTS subscriptions (
    session_id uuid PRIMARY KEY,
    rss_token uuid UNIQUE NOT NULL,
    criteria jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
