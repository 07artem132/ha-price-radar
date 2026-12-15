CREATE TABLE deal_snapshots (
    deal_id text PRIMARY KEY,
    scan_at timestamptz NOT NULL,
    payload jsonb NOT NULL,
    first_seen timestamptz NOT NULL,
    last_seen timestamptz NOT NULL
);

CREATE INDEX deal_snapshots_last_seen ON deal_snapshots (last_seen);
