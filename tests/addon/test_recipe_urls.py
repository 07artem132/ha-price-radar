import asyncio
import re

import pytest
from aiohttp import ClientConnectorDNSError

from price_radar.app.http import HttpResponse, ReplayTransport, _public_ip, public_https_session
from price_radar.app.recipe_urls import (
    RecipeURLPolicy, RecipeURLRejected, RecipeURLSource, canonical_recipe_link, validate_recipe_url,
)
from price_radar.app.server import DATABASE, HTTP

SITE = RecipeURLSource("www.recipes.example", ("recipes.example",))
PAGE = RecipeURLPolicy(
    re.compile(r"/recipe\.php"), {"id": re.compile(r"[1-9][0-9]*")}, frozenset({"id"}),
)
ROOT = "https://www.recipes.example"


@pytest.mark.parametrize(("value", "expected"), [
    ("HTTPS://RECIPES.EXAMPLE:443/recipe.php?utm_source=mail&id=42#steps", "/recipe.php?id=42"),
    ("https://www.recipes.example/recipe/%D0%B1%D0%BE%D1%80%D1%89", "/recipe/%D0%B1%D0%BE%D1%80%D1%89"),
    ("https://www.recipes.example/recipe/борщ", "/recipe/%D0%B1%D0%BE%D1%80%D1%89"),
    ("/recipe.php?id=43", "/recipe.php?id=43"),
    ("recipe.php?id=43", "/recipe.php?id=43"),
])
def test_recipe_url_keeps_only_identity(value, expected):
    base = validate_recipe_url(ROOT + "/recipe.php?id=42", SITE, PAGE)
    policy = PAGE if expected.startswith("/recipe.php") else RecipeURLPolicy(re.compile(r"/recipe/[\w-]+"))
    assert str(validate_recipe_url(value, SITE, policy, base=base).url) == ROOT + expected


@pytest.mark.parametrize("url", [
    "http://www.recipes.example/recipe.php?id=42",
    "https://outside.example/recipe.php?id=42",
    "https://sub.recipes.example/recipe.php?id=42",
    "https://www.recipes.example:444/recipe.php?id=42",
    "https://www.recipes.example:/recipe.php?id=42",
    "https://www.recipes.example:0443/recipe.php?id=42",
    "https://www.recipes.example./recipe.php?id=42",
    "https://www..recipes.example/recipe.php?id=42",
    "https://%77ww.recipes.example/recipe.php?id=42",
    "https://www。recipes.example/recipe.php?id=42",
    "https://user@www.recipes.example/recipe.php?id=42",
    "https://www.recipes.example\\/recipe.php?id=42",
    "https://www.recipes.example\n/recipe.php?id=42",
    "https://www.recipes.example/private?id=42",
    "https://www.recipes.example/other/../recipe.php?id=42",
    "https://www.recipes.example/other/%2E%2e/recipe.php?id=42",
    "https://www.recipes.example/recipe.php/%2fsecret",
    "https://www.recipes.example/recipe.php/%252e",
    "https://www.recipes.example/recipe.php/%ff",
    "https://www.recipes.example/recipe.php/．．",
    "https://www.recipes.example/recipe.php?id=42&id=43",
    "https://www.recipes.example/recipe.php?%69d=42",
    "https://www.recipes.example/recipe.php?id=42%26other%3D43",
    "https://www.recipes.example/recipe.php?id=42;id=43",
    "https://www.recipes.example/recipe.php?id=%",
    "https://www.recipes.example/recipe.php?id=",
    "https://www.recipes.example/recipe.php?utm_source=42",
    "//www.recipes.example/recipe.php?id=42",
])
def test_untrusted_url_refused_before_http(url):
    with pytest.raises(RecipeURLRejected) as rejected:
        validate_recipe_url(url, SITE, PAGE)
    assert url not in str(rejected.value)


@pytest.mark.parametrize("host", [
    "xn--e1afmkfd.example", "приклад.example", "127.0.0.1", "0177.0.0.1", "0x7f000001",
    "[::1]", "localhost", "localhost.localdomain", "router.local", "router.home.arpa",
])
def test_local_and_ambiguous_names_cannot_be_allowed_by_profile(host):
    with pytest.raises(RecipeURLRejected):
        RecipeURLSource(host)
    with pytest.raises(RecipeURLRejected):
        RecipeURLSource("www.recipes.example", (host,))


@pytest.mark.parametrize(("host", "canonical", "expected_host"), [
    ("recipes.example", None, "recipes.example"),
    ("https://recipes.example", "https://outside.example/recipe.php?id=42", "recipes.example"),
    ("https://recipes.example/private", None, "www.recipes.example"),
    ("https://outside.example", None, "www.recipes.example"),
    ("https://recipes.example:444", None, "www.recipes.example"),
    ("http://recipes.example", None, "www.recipes.example"),
    ("recipes.example.", None, "www.recipes.example"),
    (None, "https://recipes.example/recipe.php?id=42&utm_source=mail", "recipes.example"),
    (None, "https://recipes.example/recipe.php?id=43", "www.recipes.example"),
    (None, "https://recipes.example/recipe/other?id=42", "www.recipes.example"),
])
def test_metadata_only_changes_display_link_for_same_recipe(host, canonical, expected_host):
    recipe = validate_recipe_url(ROOT + "/recipe.php?id=42", SITE, PAGE)
    link = canonical_recipe_link(recipe, SITE, PAGE, robots_host=host, canonical=canonical)
    assert link == f"https://{expected_host}/recipe.php?id=42"


async def test_addon_requests_only_validated_recipe_destination(open_client, postgres_dsn, tmp_path):
    url = ROOT + "/recipe.php?id=42"
    replay = ReplayTransport({("GET", url): HttpResponse(200, b"[]", {})})
    browser = ReplayTransport({})
    addon = await open_client(postgres_dsn, transport=replay, browser=browser, data_dir=tmp_path)
    async with asyncio.timeout(10):
        await addon.app[DATABASE].wait_ready()
    recipe = validate_recipe_url("https://recipes.example/recipe.php?id=42&ref=hidden", SITE, PAGE)
    assert (await addon.app[HTTP].request_recipe("GET", recipe)).status == 200
    assert replay.requests == [("GET", url)]
    assert not browser.requests


@pytest.mark.parametrize(("address", "public"), [
    ("10.1.2.3", False),
    ("100.64.0.1", False),
    ("127.0.0.1", False),
    ("169.254.169.254", False),
    ("172.16.0.1", False),
    ("192.168.1.10", False),
    ("224.0.0.1", False),
    ("93.184.216.34", True),
    ("::1", False),
    ("::ffff:127.0.0.1", False),
    ("64:ff9b::7f00:1", False),
    ("2002:7f00:1::", False),
    ("fc00::1", False),
    ("fe80::1", False),
    ("ff02::1", False),
    ("2606:4700::1111", True),
])
def test_only_public_connection_addresses_are_allowed(address, public):
    assert _public_ip(address) is public


async def test_real_connector_rejects_private_address_returned_by_name_resolution(socket_enabled):
    # Системне ім'я localhost розв'язується локально; жодних зовнішніх DNS чи HTTP запитів.
    async with public_https_session() as session:
        with pytest.raises(ClientConnectorDNSError, match="непублічну адресу"):
            await session.get("https://localhost/")
