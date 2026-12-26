-- Зміни вибору та годин зберігаємо незалежно від запуску HTTP і списання спроб.
CREATE TABLE catalog_schedule_history (
    revision bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    valid_from timestamptz NOT NULL,
    schedule jsonb NOT NULL
);
CREATE INDEX catalog_schedule_history_start ON catalog_schedule_history (valid_from DESC, revision DESC);
