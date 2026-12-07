CREATE TABLE IF NOT EXISTS internships (
    source text NOT NULL CHECK (source IN ('yandex', 'ozon', 'avito', 'vk')),
    external_id text NOT NULL,
    brand text NOT NULL CHECK (
        source = brand OR (source = 'ozon' AND brand = 'ozon_bank')
    ),
    title text NOT NULL,
    track text NOT NULL CHECK (track IN ('go_backend', 'ml_ds')),
    kind text NOT NULL CHECK (kind IN ('vacancy', 'program')),
    status text NOT NULL CHECK (status IN ('open', 'closed', 'unverified')),
    url text NOT NULL,
    application_url text,
    checked_at timestamptz NOT NULL,
    deadline timestamptz,
    cities text[] NOT NULL,
    work_mode text CHECK (work_mode IN ('remote', 'hybrid', 'on_site')),
    weekly_hours integer CHECK (weekly_hours BETWEEN 1 AND 168),
    requirements_text text,
    mentioned_skills text[] NOT NULL,
    eligibility text,
    PRIMARY KEY (source, external_id),
    CHECK (status <> 'open' OR application_url IS NOT NULL)
);

ALTER TABLE catalog_sync_runs
    ADD COLUMN IF NOT EXISTS verification_method text
        CHECK (verification_method IN ('manual', 'automatic')),
    ADD COLUMN IF NOT EXISTS verification_complete boolean;
