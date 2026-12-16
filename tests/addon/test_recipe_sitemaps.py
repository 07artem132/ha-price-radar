import re

import pytest

from price_radar.app.recipe_sitemaps import (
    SITEMAP_CHUNK_BYTES,
    SITEMAP_DOCUMENT_BYTES,
    SitemapDiscovery,
    SitemapError,
    SitemapParser,
    search_sitemap,
)
from price_radar.app.recipe_urls import RecipeURLPolicy, RecipeURLSource

ROOT = "https://www.recipes.example"
SITE = RecipeURLSource("www.recipes.example", ("recipes.example",))
MAPS = RecipeURLPolicy(re.compile(r"/(?:uk/)?(?:index|sitemap|recipes?-\d+|pages-\d+)\.xml(?:\.gz)?"))
RECIPES = RecipeURLPolicy(
    re.compile(r"/uk/(?:recipe/[^/]+|dish\.php)"), {"id": re.compile(r"[1-9][0-9]*")},
)


def _parse(xml, *, allow_index=True, chunk_size=37):
    parser = SitemapParser(SITE, MAPS, RECIPES, allow_index=allow_index)
    body = xml.encode()
    rows = [row for start in range(0, len(body), chunk_size)
            for row in parser.feed(body[start:start + chunk_size])]
    kind, tail = parser.finish()
    return kind, rows + tail


def test_index_and_direct_map_share_at_most_three_documents():
    discovery = SitemapDiscovery([ROOT + "/index.xml", ROOT + "/sitemap.xml"], SITE, MAPS)
    index = discovery.next_map()
    assert str(index.url.url) == ROOT + "/index.xml"
    kind, sections = _parse(f"""<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
        <sitemap><loc>{ROOT}/uk/pages-1.xml</loc><lastmod>2026-12-16</lastmod></sitemap>
        <sitemap><loc>{ROOT}/uk/recipes-1.xml</loc><lastmod>2026-12-14</lastmod></sitemap>
        <sitemap><loc>https://recipes.example/uk/recipes-2.xml.gz</loc><lastmod>2026-12-15</lastmod></sitemap>
        <sitemap><loc>{ROOT}/uk/recipes-2.xml.gz</loc><lastmod>2025-01-01</lastmod></sitemap>
        <sitemap><loc>{ROOT}/index.xml</loc></sitemap>
        <sitemap><loc>{ROOT}/ru/recipes-1.xml</loc></sitemap>
        <sitemap><loc>{ROOT}/category.xml</loc></sitemap>
        <sitemap><loc>https://other.example/uk/recipes-3.xml</loc></sitemap>
        <sitemap><loc>{ROOT}/uk/recipe/borshch</loc></sitemap>
    </sitemapindex>""")
    assert kind == "sitemapindex"
    assert len(sections) == 5
    discovery.add_index(index, sections)
    first, second = discovery.next_map(), discovery.next_map()
    assert [(str(target.url.url), target.lastmod, target.depth) for target in (first, second)] == [
        (ROOT + "/uk/recipes-2.xml.gz", "2026-12-15", 1),
        (ROOT + "/uk/recipes-1.xml", "2026-12-14", 1),
    ]
    assert discovery.next_map() is None
    with pytest.raises(SitemapError):
        _parse("<sitemapindex/>", allow_index=False)


def test_direct_map_searches_titles_and_decoded_slugs_without_media():
    discovery = SitemapDiscovery([ROOT + "/sitemap.xml"], SITE, MAPS)
    assert str(discovery.next_map().url.url) == ROOT + "/sitemap.xml"
    assert discovery.next_map() is None
    kind, recipes = _parse(f"""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
                      xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
        <url><loc>{ROOT}/uk/recipe/%D0%B1%D0%BE%D1%80%D1%89</loc></url>
        <url><loc>{ROOT}/uk/recipe/borshch-z-kvasoleiu</loc><lastmod>2026-12-16</lastmod></url>
        <url><loc>{ROOT}/uk/dish.php?id=42&amp;utm_source=test#steps</loc><title>Червоний борщ</title></url>
        <url><loc>https://recipes.example/uk/dish.php?id=42</loc><title>Борщ</title></url>
        <url><loc>{ROOT}/uk/dish.php?id=43</loc><image:title>Борщ</image:title></url>
        <url><image:image><loc>{ROOT}/uk/recipe/borshch-nested</loc></image:image></url>
        <url><image:image><image:loc>{ROOT}/uk/recipe/borshch-photo</image:loc></image:image></url>
        <url><loc>https://outside.example/uk/recipe/borshch</loc></url>
        <url><loc>{ROOT}/ru/recipe/borshch</loc></url>
        <url><loc>{ROOT}/uk/category/borshch</loc></url>
    </urlset>""", chunk_size=1)
    assert kind == "urlset"
    assert len(recipes) == 5
    results = search_sitemap("borshch", recipes)
    assert results.coverage == "limited"
    assert [(recipe.url.url.path, recipe.title, recipe.lastmod) for recipe in results.matches] == [
        ("/uk/recipe/борщ", "борщ", None),
        ("/uk/recipe/borshch-z-kvasoleiu", "borshch z kvasoleiu", "2026-12-16"),
        ("/uk/dish.php", "Червоний борщ", None),
    ]
    assert str(results.matches[-1].url.url) == ROOT + "/uk/dish.php?id=42"
    assert search_sitemap("червоний борщ", recipes).matches == (results.matches[-1],)
    assert search_sitemap("борщ з квасолею", recipes).matches == (results.matches[1],)
    assert search_sitemap("пиріг", recipes).coverage == "limited"
    assert not search_sitemap("пиріг", recipes).matches


def test_missing_map_and_numeric_only_rows_offer_no_searchable_entries():
    discovery = SitemapDiscovery(["https://outside.example/sitemap.xml"], SITE, MAPS)
    assert discovery.next_map() is None
    assert search_sitemap("борщ", (), sitemap_available=False).coverage == "missing_sitemap"
    _, rows = _parse(f"""<urlset>
        <url><loc>{ROOT}/uk/dish.php?id=42</loc></url>
        <url><loc>{ROOT}/uk/recipe/43</loc></url>
    </urlset>""")
    assert [str(row.url.url) for row in rows] == [ROOT + "/uk/dish.php?id=42", ROOT + "/uk/recipe/43"]
    result = search_sitemap("42", rows)
    assert result.coverage == "no_searchable_entries"
    assert not result.matches


@pytest.mark.parametrize("declaration", [
    "<!DOCTYPE urlset>",
    '<!DOCTYPE urlset SYSTEM "file:///not-a-sitemap">',
    '<!DOCTYPE urlset [<!ENTITY external SYSTEM "https://outside.example/entity">]>',
    '<!DOCTYPE urlset [<!ENTITY internal "borshch">]>',
])
def test_dtd_is_rejected_even_with_document_split_mid_declaration(declaration):
    with pytest.raises(SitemapError, match="DTD"):
        _parse(declaration + "<urlset/>", chunk_size=1)


def test_limits_and_incomplete_xml_are_reported_before_publication():
    parser = SitemapParser(SITE, MAPS, RECIPES, document_limit=12)
    assert not parser.feed(b"<urlset>")
    assert parser.parsed_bytes == 8
    with pytest.raises(SitemapError, match="документа"):
        parser.feed(b"<!-- too much -->")
    with pytest.raises(SitemapError):
        parser.finish()

    parser = SitemapParser(SITE, MAPS, RECIPES)
    with pytest.raises(SitemapError, match="порції"):
        parser.feed(b" " * (SITEMAP_CHUNK_BYTES + 1))
    assert SITEMAP_DOCUMENT_BYTES == 8 * 1024 * 1024

    parser = SitemapParser(SITE, MAPS, RECIPES, address_limit=1)
    row = f"<url><loc>{ROOT}/uk/recipe/борщ</loc></url>".encode()
    parsed, = parser.feed(b"<urlset>" + row)
    assert parser.address_count == 1
    assert parser.payload_bytes == len(str(parsed.url.url).encode()) + len("борщ".encode()) * 2
    with pytest.raises(SitemapError, match="адрес"):
        parser.feed(row)

    parser = SitemapParser(SITE, MAPS, RECIPES, payload_limit=1)
    with pytest.raises(SitemapError, match="корисних даних"):
        parser.feed(b"<urlset>" + row)

    with pytest.raises(SitemapError, match="XML"):
        _parse(f"<urlset><url><loc>{ROOT}/uk/recipe/борщ</loc></url>")


def test_normalization_cannot_expand_past_url_or_key_limits():
    _, rows = _parse(f"""<urlset>
        <url><loc>{ROOT}/uk/recipe/{'ї' * 800}</loc></url>
        <url><loc>{ROOT}/uk/recipe/борщ-{'ю' * 300}</loc></url>
    </urlset>""")
    row, = rows
    assert len(row.key) <= 256
    assert search_sitemap("борщ", rows).matches == (row,)
