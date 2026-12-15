-- Хост із браузерною перевіркою 24 год ходить через браузерний рушій (D22); пауза й режим живуть в одному рядку.
ALTER TABLE host_pauses ALTER COLUMN until DROP NOT NULL;
ALTER TABLE host_pauses ADD COLUMN browser_until timestamptz;
