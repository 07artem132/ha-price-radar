CREATE TABLE history_storage (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    mode text NOT NULL CHECK (mode IN ('postgresql', 'timescaledb')),
    reason text,
    CHECK ((mode = 'postgresql') = (reason IS NOT NULL))
);
