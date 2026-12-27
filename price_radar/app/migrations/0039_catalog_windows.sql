CREATE TABLE catalog_windows (
    window_day date PRIMARY KEY,
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL CHECK (ends_at > starts_at),
    allowed_from timestamptz NOT NULL CHECK (allowed_from >= starts_at),
    allowed_until timestamptz NOT NULL CHECK (allowed_until <= ends_at),
    host_limit numeric NOT NULL CHECK (host_limit > 0),
    zakaz_host_limit numeric NOT NULL CHECK (zakaz_host_limit > 0),
    policy_revision bigint NOT NULL
);

CREATE TABLE catalog_chain_windows (
    window_day date NOT NULL REFERENCES catalog_windows (window_day),
    chain text NOT NULL,
    allowed_from timestamptz NOT NULL,
    allowed_until timestamptz NOT NULL,
    attempt_limit numeric CHECK (attempt_limit > 0),
    attempts bigint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    PRIMARY KEY (window_day, chain)
);

CREATE TABLE catalog_host_attempts (
    window_day date NOT NULL REFERENCES catalog_windows (window_day),
    host text NOT NULL,
    attempts bigint NOT NULL CHECK (attempts > 0),
    last_attempt_at timestamptz NOT NULL,
    PRIMARY KEY (window_day, host)
);
