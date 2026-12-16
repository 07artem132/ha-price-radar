ALTER TABLE chain_accounts ADD COLUMN manual_sync_at timestamptz;
ALTER TABLE offers ADD COLUMN promotion_ends_at timestamptz;
ALTER TABLE prices ADD COLUMN from_mcp boolean NOT NULL DEFAULT false;

CREATE TABLE account_request_limits (
    chain text NOT NULL REFERENCES chain_accounts (chain) ON DELETE CASCADE,
    scope text NOT NULL,
    day date NOT NULL,
    used integer NOT NULL,
    PRIMARY KEY (chain, scope, day)
);
