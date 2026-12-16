CREATE TABLE recipe_robots (
    host text PRIMARY KEY,
    revision bigint NOT NULL,
    read_at timestamptz NOT NULL,
    interval_seconds double precision NOT NULL CHECK (interval_seconds >= 1),
    sitemaps text[] NOT NULL,
    host_hint text,
    visit_times text[] NOT NULL
);
