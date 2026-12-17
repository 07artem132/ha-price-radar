CREATE TABLE recipe_pantry_revision (
    singleton boolean PRIMARY KEY CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0)
);
INSERT INTO recipe_pantry_revision (singleton) VALUES (true);

CREATE TABLE recipe_pantry_stock (
    id uuid PRIMARY KEY,
    product text NOT NULL,
    query text NOT NULL,
    unit text NOT NULL,
    quantity_numerator numeric NOT NULL CHECK (quantity_numerator > 0),
    quantity_denominator numeric NOT NULL CHECK (quantity_denominator > 0),
    cost_numerator numeric CHECK (cost_numerator >= 0),
    cost_denominator numeric CHECK (cost_denominator > 0),
    CHECK ((cost_numerator IS NULL) = (cost_denominator IS NULL)),
    UNIQUE (product, query, unit)
);

CREATE TABLE recipe_pantry_confirmations (
    id uuid PRIMARY KEY,
    request_hash bytea NOT NULL,
    result jsonb NOT NULL
);
