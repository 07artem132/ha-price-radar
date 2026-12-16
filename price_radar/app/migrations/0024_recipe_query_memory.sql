CREATE TABLE recipe_query_memory (
    product_key text PRIMARY KEY,
    query text,
    revision uuid NOT NULL
);
