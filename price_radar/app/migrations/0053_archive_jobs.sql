CREATE SEQUENCE archive_jobs_finished_seq;

CREATE TABLE archive_jobs (
    id text PRIMARY KEY CHECK (id ~ '^[0-9a-f]{32}$'),
    seq integer GENERATED ALWAYS AS IDENTITY UNIQUE,
    action text NOT NULL CHECK (action IN ('import', 'export')),
    terminal jsonb,
    finished_seq bigint
);
