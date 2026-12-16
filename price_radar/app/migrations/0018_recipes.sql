CREATE TABLE recipes (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    source_key text NOT NULL,
    site_name text NOT NULL,
    source_url text NOT NULL CHECK (source_url LIKE 'https://_%'),
    dish_key text NOT NULL,
    title text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 200),
    servings numeric CHECK (servings > 0),
    time_seconds integer CHECK (time_seconds >= 0),
    time_kind text CHECK (time_kind IN ('total', 'prep', 'cook')),
    -- Масив зберігає порядок; кожен рядок має сталий id, незалежний від позиції.
    ingredients jsonb NOT NULL CHECK (
        jsonb_typeof(ingredients) = 'array' AND jsonb_array_length(ingredients) BETWEEN 1 AND 100
    ),
    photo_url text CHECK (photo_url LIKE 'https://_%'),
    CHECK ((time_seconds IS NULL) = (time_kind IS NULL)),
    UNIQUE (source_key, source_url, dish_key)
);
