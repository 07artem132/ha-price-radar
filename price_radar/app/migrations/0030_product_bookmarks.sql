CREATE TABLE product_bookmarks (
    product_key text PRIMARY KEY,
    saved_at timestamptz NOT NULL,
    title_snapshot text NOT NULL
);
