CREATE TABLE product_hidden_categories (
    ha_user_id text NOT NULL,
    category text NOT NULL,
    PRIMARY KEY (ha_user_id, category)
);

CREATE TABLE product_priority_revisions (
    ha_user_id text PRIMARY KEY,
    revision bigint NOT NULL CHECK (revision > 0)
);
