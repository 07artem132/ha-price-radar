CREATE TABLE recipe_sitemaps (
    id uuid PRIMARY KEY,
    host text NOT NULL,
    url text NOT NULL CHECK (octet_length(url) <= 2048),
    revision bigint NOT NULL,
    kind text NOT NULL CHECK (kind IN ('urlset', 'sitemapindex')),
    lastmod text,
    read_at timestamptz NOT NULL,
    declarations text NOT NULL,
    address_count integer NOT NULL,
    payload_bytes integer NOT NULL,
    UNIQUE (host, url)
);

CREATE TABLE recipe_sitemap_entries (
    section uuid NOT NULL REFERENCES recipe_sitemaps(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,
    url text NOT NULL CHECK (octet_length(url) <= 2048),
    title text,
    search_key text CHECK (char_length(search_key) <= 256),
    lastmod text
);

CREATE INDEX recipe_sitemap_entries_section_url ON recipe_sitemap_entries(section, url);
