CREATE TABLE IF NOT EXISTS vacancy_embeddings (
    source text NOT NULL,
    external_id text NOT NULL,
    model_version text NOT NULL,
    document_hash text NOT NULL,
    embedding vector(384) NOT NULL,
    PRIMARY KEY (source, external_id),
    FOREIGN KEY (source, external_id)
        REFERENCES vacancies(source, external_id) ON DELETE CASCADE
);
