CREATE TABLE stores (
    chain text NOT NULL,
    store_id text NOT NULL,
    name text NOT NULL,
    address text NOT NULL,
    lat double precision NOT NULL CHECK (lat BETWEEN -90 AND 90),
    lon double precision NOT NULL CHECK (lon BETWEEN -180 AND 180),
    city text,
    pickup_mode text NOT NULL CHECK (pickup_mode IN ('shelf', 'online_pickup')),
    refreshed_at timestamptz NOT NULL,
    gone_at timestamptz,
    PRIMARY KEY (chain, store_id)
);

CREATE TABLE store_selection (
    chain text PRIMARY KEY,
    store_id text NOT NULL,
    manual boolean NOT NULL,
    fail_streak integer NOT NULL DEFAULT 0 CHECK (fail_streak >= 0),
    selected_at timestamptz NOT NULL,
    FOREIGN KEY (chain, store_id) REFERENCES stores (chain, store_id)
);

-- Порожній успішний перелік теж кешується.
CREATE TABLE store_catalogs (
    catalog text PRIMARY KEY,
    refreshed_at timestamptz NOT NULL
);

CREATE TABLE host_pauses (
    host text PRIMARY KEY,
    until timestamptz NOT NULL,
    step integer NOT NULL CHECK (step >= 0)
);
