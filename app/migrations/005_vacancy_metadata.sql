ALTER TABLE vacancies
    ADD COLUMN IF NOT EXISTS employer text,
    ADD COLUMN IF NOT EXISTS requirements_text text,
    ADD COLUMN IF NOT EXISTS application_url text,
    ADD COLUMN IF NOT EXISTS source_home text;
