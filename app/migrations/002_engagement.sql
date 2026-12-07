CREATE TABLE IF NOT EXISTS search_results (
    result_id uuid PRIMARY KEY,
    session_id uuid NOT NULL,
    ranking_version text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS search_results_session_time_idx
    ON search_results (session_id, created_at, result_id);

CREATE TABLE IF NOT EXISTS search_impressions (
    result_id uuid NOT NULL REFERENCES search_results (result_id),
    position integer NOT NULL CHECK (position > 0),
    source text NOT NULL,
    external_id text NOT NULL,
    PRIMARY KEY (result_id, position),
    UNIQUE (result_id, source, external_id)
);

CREATE TABLE IF NOT EXISTS vacancy_events (
    session_id uuid NOT NULL,
    action_id uuid NOT NULL,
    result_id uuid NOT NULL,
    position integer NOT NULL,
    action text NOT NULL CHECK (action IN ('save', 'unsave', 'dismiss', 'restore', 'open')),
    reason text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (session_id, action_id),
    FOREIGN KEY (result_id, position) REFERENCES search_impressions (result_id, position),
    CHECK ((action = 'dismiss') = (reason IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS vacancy_events_result_idx ON vacancy_events (result_id, action);

CREATE TABLE IF NOT EXISTS vacancy_preferences (
    session_id uuid NOT NULL,
    source text NOT NULL,
    external_id text NOT NULL,
    state text NOT NULL CHECK (state IN ('saved', 'dismissed')),
    result_id uuid NOT NULL,
    position integer NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (session_id, source, external_id),
    FOREIGN KEY (result_id, position) REFERENCES search_impressions (result_id, position)
);
