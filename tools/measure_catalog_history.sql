-- Експеримент: тільки кластер tools/measure-catalog-history.sh.
CREATE SCHEMA cold;
CREATE TABLE cold.hot (LIKE public.prices INCLUDING ALL);
CREATE TYPE cold.price_state AS (
    price numeric, old_price numeric, conditional_offer text, unit_price_unit text,
    package jsonb, public_quantity jsonb, quantity_terms jsonb, archive_source text
);
CREATE TABLE cold.blocks (
    product_key text NOT NULL, scope_id text NOT NULL, month date NOT NULL,
    observed bigint NOT NULL CHECK (observed BETWEEN 1 AND 2147483647),
    watch_seen bigint NOT NULL, catalog_seen bigint NOT NULL, from_mcp bigint NOT NULL,
    seen_at timestamptz[] NOT NULL, winner_source text[] NOT NULL,
    version smallint NOT NULL DEFAULT 1 CHECK (version = 1),
    PRIMARY KEY (product_key, scope_id, month),
    CHECK (extract(day FROM month) = 1),
    CHECK ((observed >> ((month + interval '1 month')::date - month)) = 0),
    CHECK ((watch_seen | catalog_seen) = observed AND (from_mcp & observed) = from_mcp),
    CHECK (cardinality(seen_at) = bit_count(observed::bit(31))
           AND cardinality(winner_source) = cardinality(seen_at))
);
CREATE INDEX blocks_month ON cold.blocks (month);
CREATE TABLE cold.changes (
    product_key text NOT NULL, scope_id text NOT NULL, month date NOT NULL,
    offset_day integer NOT NULL CHECK (offset_day BETWEEN 0 AND 30), state cold.price_state NOT NULL,
    PRIMARY KEY (product_key, scope_id, month, offset_day),
    FOREIGN KEY (product_key, scope_id, month) REFERENCES cold.blocks ON DELETE CASCADE
);
CREATE VIEW cold.prices AS
SELECT product_key, scope_id, day, price, old_price, seen_at, from_mcp, winner_source, conditional_offer,
       unit_price_unit, package, public_quantity, quantity_terms, archive_source, watch_seen, catalog_seen
FROM cold.hot
UNION ALL
SELECT b.product_key, b.scope_id, b.month + d.n, (c.state).price, (c.state).old_price, b.seen_at[d.i],
       (b.from_mcp & (1::bigint << d.n)) <> 0, b.winner_source[d.i], (c.state).conditional_offer,
       (c.state).unit_price_unit, (c.state).package, (c.state).public_quantity, (c.state).quantity_terms, (c.state).archive_source,
       (b.watch_seen & (1::bigint << d.n)) <> 0, (b.catalog_seen & (1::bigint << d.n)) <> 0
FROM cold.blocks b
CROSS JOIN LATERAL (
    SELECT n, (row_number() OVER (ORDER BY n))::integer AS i
    FROM generate_series(0, 30) n WHERE (b.observed & (1::bigint << n)) <> 0
) d
CROSS JOIN LATERAL (
    SELECT state FROM cold.changes c
    WHERE (c.product_key, c.scope_id, c.month) = (b.product_key, b.scope_id, b.month)
      AND c.offset_day <= d.n
    ORDER BY c.offset_day DESC LIMIT 1
) c;

-- Пакуємо тільки виділені виконавцем пари з одного закритого місяця.
CREATE FUNCTION cold.pack(month_start date) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO cold.blocks (product_key, scope_id, month, observed, watch_seen, catalog_seen, from_mcp,
                             seen_at, winner_source)
    SELECT product_key, scope_id, month_start, bit_or(1::bigint << (day - month_start)),
           coalesce(bit_or(1::bigint << (day - month_start)) FILTER (WHERE watch_seen), 0),
           coalesce(bit_or(1::bigint << (day - month_start)) FILTER (WHERE catalog_seen), 0),
           coalesce(bit_or(1::bigint << (day - month_start)) FILTER (WHERE from_mcp), 0),
           array_agg(seen_at ORDER BY day), array_agg(winner_source ORDER BY day)
    FROM pg_temp.prices GROUP BY product_key, scope_id;
    INSERT INTO cold.changes
    SELECT product_key, scope_id, month_start, day - month_start, state
    FROM (
        SELECT *, lag(state) OVER (PARTITION BY product_key, scope_id ORDER BY day) AS previous
        FROM (
            SELECT product_key, scope_id, day,
                   ROW(price,old_price,conditional_offer,unit_price_unit,package,public_quantity,quantity_terms, archive_source)
                       ::cold.price_state AS state
            FROM pg_temp.prices
        ) states
    ) changes WHERE ROW(state) IS DISTINCT FROM ROW(previous);
END $$;

CREATE SCHEMA weekly;
CREATE TABLE weekly.state (
    valid boolean NOT NULL DEFAULT false,
    today date,
    as_of timestamptz
);
INSERT INTO weekly.state DEFAULT VALUES;
CREATE TABLE weekly.summary (
    product_key text NOT NULL, scope_id text NOT NULL, monday date NOT NULL,
    minimum numeric NOT NULL, maximum numeric NOT NULL, observed bigint NOT NULL,
    PRIMARY KEY (product_key, scope_id, monday)
);
CREATE FUNCTION weekly.invalidate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE weekly.state SET valid = false WHERE valid;
    RETURN NULL;
END $$;
CREATE TRIGGER history_invalidates_weekly AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.prices
FOR EACH STATEMENT EXECUTE FUNCTION weekly.invalidate();
CREATE TRIGGER policy_invalidates_weekly AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.settings
FOR EACH STATEMENT EXECUTE FUNCTION weekly.invalidate();
