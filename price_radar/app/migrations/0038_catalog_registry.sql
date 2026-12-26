CREATE TABLE catalog_registry_versions (
    version bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    base_revision bigint NOT NULL CHECK (base_revision >= 0),
    author text NOT NULL,
    reason text NOT NULL,
    created_at timestamptz NOT NULL
);

CREATE TABLE catalog_registry_categories (
    version bigint NOT NULL REFERENCES catalog_registry_versions,
    key text NOT NULL,
    position integer NOT NULL,
    title text NOT NULL,
    parent text,
    PRIMARY KEY (version, key),
    FOREIGN KEY (version, parent) REFERENCES catalog_registry_categories DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE catalog_registry_fields (
    version bigint NOT NULL REFERENCES catalog_registry_versions,
    key text NOT NULL,
    category text NOT NULL,
    title text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('boolean', 'integer', 'decimal', 'enum', 'enum_set', 'text')),
    unit text,
    basis text,
    multiple boolean NOT NULL,
    minimum numeric,
    maximum numeric,
    filters text[] NOT NULL,
    matching_role text NOT NULL CHECK (matching_role IN ('none', 'essential')),
    handler text NOT NULL,
    PRIMARY KEY (version, key),
    FOREIGN KEY (version, category) REFERENCES catalog_registry_categories,
    CHECK (minimum <= maximum)
);

CREATE TABLE catalog_registry_values (
    version bigint NOT NULL,
    field text NOT NULL,
    key text NOT NULL,
    title text NOT NULL,
    PRIMARY KEY (version, field, key),
    FOREIGN KEY (version, field) REFERENCES catalog_registry_fields
);

CREATE TABLE catalog_registry_labels (
    version bigint NOT NULL,
    field text NOT NULL,
    value_key text NOT NULL DEFAULT '',
    value_reference text GENERATED ALWAYS AS (NULLIF(value_key, '')) STORED,
    locale text NOT NULL,
    title text NOT NULL,
    PRIMARY KEY (version, field, value_key, locale),
    FOREIGN KEY (version, field) REFERENCES catalog_registry_fields,
    FOREIGN KEY (version, field, value_reference) REFERENCES catalog_registry_values
);

CREATE TABLE catalog_registry_seals (
    version bigint PRIMARY KEY REFERENCES catalog_registry_versions
);

CREATE TABLE catalog_registry_projected_fields (
    version bigint NOT NULL REFERENCES catalog_registry_seals,
    category text NOT NULL,
    field text NOT NULL,
    PRIMARY KEY (version, category, field),
    FOREIGN KEY (version, category) REFERENCES catalog_registry_categories,
    FOREIGN KEY (version, field) REFERENCES catalog_registry_fields
);

CREATE TABLE catalog_registry_projections (
    version bigint PRIMARY KEY REFERENCES catalog_registry_seals,
    previous_version bigint REFERENCES catalog_registry_projections
);

CREATE TABLE catalog_registry_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL CHECK (revision > 0),
    active_version bigint NOT NULL REFERENCES catalog_registry_projections,
    draft_revision bigint NOT NULL DEFAULT 0 CHECK (draft_revision >= 0),
    draft_version bigint REFERENCES catalog_registry_seals
);

CREATE TABLE catalog_registry_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    action text NOT NULL CHECK (action IN ('seed', 'draft', 'check', 'activate', 'rollback')),
    revision bigint NOT NULL,
    version bigint NOT NULL REFERENCES catalog_registry_seals,
    author text NOT NULL,
    reason text NOT NULL,
    at timestamptz NOT NULL,
    report jsonb
);

CREATE INDEX catalog_registry_audit_version ON catalog_registry_audit (version, action, id DESC);

CREATE FUNCTION require_open_catalog_registry_version() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF TG_TABLE_NAME = 'catalog_registry_projected_fields' THEN
            IF NOT EXISTS (SELECT FROM catalog_registry_projections WHERE version = NEW.version) THEN
                RETURN NEW;
            END IF;
        ELSIF NOT EXISTS (SELECT FROM catalog_registry_seals WHERE version = NEW.version) THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'Catalog registry versions cannot be modified';
END;
$$;

CREATE FUNCTION reject_catalog_registry_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Catalog registry records cannot be modified';
END;
$$;

CREATE TRIGGER catalog_registry_categories_immutable BEFORE INSERT OR UPDATE OR DELETE ON catalog_registry_categories
    FOR EACH ROW EXECUTE FUNCTION require_open_catalog_registry_version();
CREATE TRIGGER catalog_registry_fields_immutable BEFORE INSERT OR UPDATE OR DELETE ON catalog_registry_fields
    FOR EACH ROW EXECUTE FUNCTION require_open_catalog_registry_version();
CREATE TRIGGER catalog_registry_values_immutable BEFORE INSERT OR UPDATE OR DELETE ON catalog_registry_values
    FOR EACH ROW EXECUTE FUNCTION require_open_catalog_registry_version();
CREATE TRIGGER catalog_registry_labels_immutable BEFORE INSERT OR UPDATE OR DELETE ON catalog_registry_labels
    FOR EACH ROW EXECUTE FUNCTION require_open_catalog_registry_version();
CREATE TRIGGER catalog_registry_versions_immutable BEFORE UPDATE OR DELETE ON catalog_registry_versions
    FOR EACH ROW EXECUTE FUNCTION reject_catalog_registry_change();
CREATE TRIGGER catalog_registry_seals_immutable BEFORE UPDATE OR DELETE ON catalog_registry_seals
    FOR EACH ROW EXECUTE FUNCTION reject_catalog_registry_change();
CREATE TRIGGER catalog_registry_audit_immutable BEFORE UPDATE OR DELETE ON catalog_registry_audit
    FOR EACH ROW EXECUTE FUNCTION reject_catalog_registry_change();
CREATE TRIGGER catalog_registry_projected_fields_immutable
    BEFORE INSERT OR UPDATE OR DELETE ON catalog_registry_projected_fields
    FOR EACH ROW EXECUTE FUNCTION require_open_catalog_registry_version();
CREATE TRIGGER catalog_registry_projections_immutable BEFORE UPDATE OR DELETE ON catalog_registry_projections
    FOR EACH ROW EXECUTE FUNCTION reject_catalog_registry_change();
