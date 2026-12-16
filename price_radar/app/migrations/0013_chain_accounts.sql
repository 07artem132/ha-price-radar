CREATE TABLE chain_accounts (
    chain text PRIMARY KEY CHECK (chain IN ('silpo', 'atb', 'varus')),
    state text NOT NULL CHECK (state IN ('needs_login', 'connected', 'expired', 'error')),
    label text,
    secret bytea,
    expires_at timestamptz,
    connected_at timestamptz,
    last_sync timestamptz,
    reason text CHECK (reason IN ('tools_changed', 'format_changed', 'blocked', 'network')),
    bonuses jsonb
);
