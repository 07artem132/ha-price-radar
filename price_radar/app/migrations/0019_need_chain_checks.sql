CREATE TABLE need_chain_checks (
    watch_id bigint NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
    chain text NOT NULL,
    revision integer NOT NULL,
    checked_at timestamptz NOT NULL,
    PRIMARY KEY (watch_id, chain)
);

INSERT INTO settings (key, value)
SELECT 'policy.min_real_discount', value->'min_real_discount'
FROM settings
WHERE key = 'discovery' AND value ? 'min_real_discount'
ON CONFLICT (key) DO NOTHING;
