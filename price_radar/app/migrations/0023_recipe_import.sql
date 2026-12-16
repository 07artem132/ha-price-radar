ALTER TABLE recipes
    ADD COLUMN page_key text,
    ADD COLUMN current_dish_key text,
    ADD COLUMN import_signature text,
    ADD COLUMN times jsonb NOT NULL DEFAULT '[]'::jsonb;

UPDATE recipes SET
    page_key = regexp_replace(regexp_replace(source_url, '^https://[^/]+', 'https://' || source_key), '/(\?|$)', '\1'),
    current_dish_key = dish_key,
    times = CASE WHEN time_kind IS NULL THEN '[]'::jsonb
            ELSE jsonb_build_array(jsonb_build_object('kind', time_kind, 'seconds', time_seconds::text)) END;

CREATE UNIQUE INDEX recipes_current_dish ON recipes (source_key, page_key, current_dish_key);
CREATE INDEX recipes_page_title ON recipes (source_key, page_key, lower(title));
