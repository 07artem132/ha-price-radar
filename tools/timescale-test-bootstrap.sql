-- Запускати тільки в одноразовій службі CI/WSL від адміністратора PostgreSQL.
\set ON_ERROR_STOP on
CREATE ROLE radar_ts_test LOGIN PASSWORD 'radar-ts-test' NOSUPERUSER NOINHERIT;
CREATE DATABASE radar_ts_storage TEMPLATE template0;
CREATE DATABASE radar_plain_storage TEMPLATE template0;
GRANT CONNECT, CREATE ON DATABASE radar_ts_storage TO radar_ts_test;
GRANT CONNECT, CREATE ON DATABASE radar_plain_storage TO radar_ts_test;
\connect radar_ts_storage
CREATE SCHEMA radar_ts_api;
CREATE EXTENSION timescaledb WITH SCHEMA radar_ts_api VERSION '2.31.0';
GRANT USAGE ON SCHEMA radar_ts_api TO radar_ts_test;
-- Лише для фізичної перевірки повторного стиснення фікстурою.
GRANT USAGE ON SCHEMA _timescaledb_catalog TO radar_ts_test;
GRANT SELECT ON _timescaledb_catalog.chunk TO radar_ts_test;
ALTER DATABASE radar_ts_storage SET timescaledb.telemetry_level = 'off';
