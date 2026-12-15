ALTER TABLE watches
    ADD COLUMN dismissed_in_todo boolean,
    ADD CHECK (dismissed OR dismissed_in_todo IS NULL);
