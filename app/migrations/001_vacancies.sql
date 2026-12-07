CREATE TABLE IF NOT EXISTS vacancies (
    source text NOT NULL,
    external_id text NOT NULL,
    title text NOT NULL,
    role text NOT NULL,
    region text,
    published_on date NOT NULL,
    url text NOT NULL,
    grade text,
    work_mode text,
    salary_min integer,
    salary_max integer,
    currency text,
    has_requirements_text boolean NOT NULL,
    mentioned_skills text[] NOT NULL,
    snapshot_on date NOT NULL,
    PRIMARY KEY (source, external_id)
);
