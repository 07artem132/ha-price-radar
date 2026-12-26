CREATE TABLE catalog_storage_revision (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0
);
INSERT INTO catalog_storage_revision DEFAULT VALUES;

CREATE TABLE catalog_storage_policy (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    quota_bytes bigint NOT NULL CHECK (quota_bytes > 0),
    reserve_bytes bigint NOT NULL CHECK (reserve_bytes > 0)
);

CREATE TABLE catalog_storage_samples (
    sample_day date PRIMARY KEY,
    sampled_at timestamptz NOT NULL,
    database_bytes bigint NOT NULL CHECK (database_bytes >= 0)
);

-- Розклад існує навіть без рядка каталожного запуску чи фізичної спроби.
CREATE TABLE catalog_capacity_windows (
    window_start timestamptz NOT NULL,
    schedule_revision bigint NOT NULL,
    window_end timestamptz NOT NULL CHECK (window_end > window_start),
    targets_known boolean NOT NULL,
    planned_at timestamptz,
    queue text[] NOT NULL DEFAULT '{}',
    queue_head_attempts bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (window_start, schedule_revision)
);

CREATE TABLE catalog_capacity_targets (
    window_start timestamptz NOT NULL,
    schedule_revision bigint NOT NULL,
    target_id text NOT NULL,
    target_revision bigint NOT NULL,
    host text NOT NULL,
    mode text NOT NULL CHECK (mode IN ('full', 'sample')),
    supported boolean NOT NULL,
    opens_at timestamptz NOT NULL,
    deadline timestamptz NOT NULL,
    last_complete timestamptz,
    initial_pages bigint CHECK (initial_pages >= 0),
    initial_attempts bigint CHECK (initial_attempts >= 0),
    expected_pages bigint CHECK (expected_pages >= 0),
    expected_attempts bigint CHECK (expected_attempts >= 0),
    reserved_attempts bigint NOT NULL DEFAULT 0 CHECK (reserved_attempts >= 0),
    deficit_attempts bigint NOT NULL DEFAULT 0 CHECK (deficit_attempts >= 0),
    deficit_seconds double precision NOT NULL DEFAULT 0 CHECK (deficit_seconds >= 0),
    forecast_reason text,
    attempts bigint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    pages bigint NOT NULL DEFAULT 0 CHECK (pages >= 0),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'paused', 'complete', 'missed')),
    reason text,
    fresh bigint NOT NULL DEFAULT 0 CHECK (fresh >= 0),
    stale bigint NOT NULL DEFAULT 0 CHECK (stale >= 0),
    PRIMARY KEY (window_start, schedule_revision, target_id),
    FOREIGN KEY (window_start, schedule_revision)
        REFERENCES catalog_capacity_windows (window_start, schedule_revision) ON DELETE CASCADE
);
