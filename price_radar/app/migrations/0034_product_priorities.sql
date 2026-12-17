CREATE TABLE product_priority_profiles (
    ha_user_id text PRIMARY KEY,
    profile jsonb NOT NULL
);

CREATE TABLE product_personal_entries (
    ha_user_id text NOT NULL,
    variant_key text NOT NULL,
    entry jsonb NOT NULL,
    PRIMARY KEY (ha_user_id, variant_key)
);
