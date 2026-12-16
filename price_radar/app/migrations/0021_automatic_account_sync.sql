CREATE TABLE account_auto_sync (
    chain text PRIMARY KEY,
    scan_day date NOT NULL,
    attempt_day date
);
