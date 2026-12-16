"""Потоковий розбір і локальний пошук у картах сайтів рецептів."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from unicodedata import normalize
from xml.parsers import expat

from .recipe_urls import RecipeURL, RecipeURLPolicy, RecipeURLRejected, RecipeURLSource, validate_recipe_url

SITEMAP_CHUNK_BYTES = 64 * 1024
SITEMAP_DOCUMENT_BYTES = 8 * 1024 * 1024
SITEMAP_PROFILE_ADDRESSES = 50_000
SITEMAP_URL_BYTES = 2048
SITEMAP_KEY_CHARS = 256
SITEMAP_PUBLISHED_BYTES = 48 * 1024 * 1024
SITEMAP_STAGING_BYTES = 16 * 1024 * 1024

SITEMAP_XML_REQUESTS = 3
SITEMAP_SEARCH_RESULTS = 10
_TITLE_CHARS = 200
_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
_LASTMOD = re.compile(r"\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d))?", re.ASCII)
_RECIPE_MAP = re.compile(r"(?:^|\W|_)(?:recipes?|re[ct]epts?|retsepty?|рецепт\w*)(?:\W|_|\d|$)")
_UKRAINIAN_MAP = re.compile(r"(?:^|[/_.-])(?:uk|ukr|ua)(?:[/_.-]|$)")
_WORD = re.compile(r"[^\W_]+")
_APOSTROPHES = str.maketrans("", "", "'’ʼ‘")
_UKRAINIAN = str.maketrans(dict(zip(
    "абвгґдежзиіїйклмнопрстуфхцчшщьюяє",
    ("a", "b", "v", "h", "g", "d", "e", "zh", "z", "y", "i", "i", "i", "k", "l", "m", "n",
     "o", "p", "r", "s", "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "", "iu", "ia", "ie"),
    strict=True,
)))
_INITIAL = {"є": "ye", "ї": "yi", "й": "y", "ю": "yu", "я": "ya"}
_SCRIPT_SUFFIXES = frozenset({"php", "asp", "aspx", "cgi"})
_MIN_DATE = datetime.min.replace(tzinfo=timezone.utc)

SitemapKind = Literal["urlset", "sitemapindex"]
SitemapCoverage = Literal["limited", "missing_sitemap", "no_searchable_entries"]


class SitemapError(ValueError):
    """Помилка карти без сирого XML, адрес і пошукового тексту."""


@dataclass(frozen=True, slots=True)
class SitemapSection:
    url: RecipeURL
    lastmod: str | None = None


@dataclass(frozen=True, slots=True)
class SitemapRecipe:
    url: RecipeURL
    title: str | None
    key: str
    lastmod: str | None = None


@dataclass(frozen=True, slots=True)
class SitemapTarget:
    url: RecipeURL
    lastmod: str | None
    depth: Literal[0, 1]


@dataclass(frozen=True, slots=True)
class SitemapSearch:
    matches: tuple[SitemapRecipe, ...]
    coverage: SitemapCoverage


def _date(value: str | None) -> datetime | None:
    if value and _LASTMOD.fullmatch(value):
        try:
            stamp = datetime.fromisoformat(value)
            return stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        except (ValueError, OverflowError):
            pass
    return None


def _validate(value: str, source: RecipeURLSource, policy: RecipeURLPolicy) -> RecipeURL | None:
    try:
        url = validate_recipe_url(value, source, policy)
    except RecipeURLRejected:
        return None
    # Перевірена URL уже закодована в ASCII.
    return url if len(str(url.url)) <= SITEMAP_URL_BYTES else None


def _words(value: str) -> list[str]:
    return _WORD.findall(normalize("NFC", value).casefold().translate(_APOSTROPHES))


def _transliterate(word: str) -> str:
    word = word.replace("зг", "zgh")
    if (initial := _INITIAL.get(word[0])) is not None:
        return initial + word[1:].translate(_UKRAINIAN)
    return word.translate(_UKRAINIAN)


def _recipe(url: RecipeURL, title: str | None, lastmod: str | None) -> SitemapRecipe:
    segment = url.url.path.rstrip("/").rsplit("/", 1)[-1]
    stem, _, extension = segment.rpartition(".")
    if extension in _SCRIPT_SUFFIXES and url.url.query.get("id", "").isdecimal():
        slug = ""
    else:
        slug = stem if extension in _SCRIPT_SUFFIXES or extension in {"html", "htm"} else segment
        slug = " ".join(re.split(r"[-_\s]+", slug)).strip() if any(char.isalpha() for char in slug) else ""
    # Назва й slug — незалежні поля: слова не мають утворювати збіг через межу полів.
    name_key = " ".join(_words(title)) if title else ""
    slug_key = " ".join(_words(slug))
    if name_key and slug_key and name_key != slug_key:
        key = f"{name_key}\n{slug_key}"[:SITEMAP_KEY_CHARS]
    else:
        key = (name_key or slug_key)[:SITEMAP_KEY_CHARS]
    return SitemapRecipe(url, title or slug[:_TITLE_CHARS] or None, key, lastmod)


class SitemapParser:
    """Приймає вже розпаковані порції; рядки чинні лише після успішного finish()."""

    def __init__(
        self, source: RecipeURLSource, map_policy: RecipeURLPolicy, recipe_policy: RecipeURLPolicy, *,
        allow_index: bool = True, document_limit: int = SITEMAP_DOCUMENT_BYTES,
        address_limit: int = SITEMAP_PROFILE_ADDRESSES, payload_limit: int = SITEMAP_STAGING_BYTES,
    ) -> None:
        self._source, self._map_policy, self._recipe_policy = source, map_policy, recipe_policy
        self._allow_index = allow_index
        self._document_limit = min(document_limit, SITEMAP_DOCUMENT_BYTES)
        self._address_limit = min(address_limit, SITEMAP_PROFILE_ADDRESSES)
        self._payload_limit = min(payload_limit, SITEMAP_STAGING_BYTES)
        self.parsed_bytes = self.address_count = self.payload_bytes = 0
        self._depth = 0
        self._kind: SitemapKind | None = None
        self._namespace = ""
        self._entry = False
        self._fields: dict[str, str] = {}
        self._field: str | None = None
        self._parts: list[str] = []
        self._field_chars = 0
        self._field_limit = 0
        self._rows: list[SitemapSection | SitemapRecipe] = []
        self._closed = False
        self._parser = expat.ParserCreate(namespace_separator="|")
        self._parser.StartElementHandler = self._start
        self._parser.EndElementHandler = self._end
        self._parser.CharacterDataHandler = self._text
        self._parser.StartDoctypeDeclHandler = self._forbidden
        self._parser.EntityDeclHandler = self._forbidden
        self._parser.ExternalEntityRefHandler = self._forbidden

    @staticmethod
    def _forbidden(*_args: object) -> None:
        raise SitemapError("DTD і зовнішні сутності в карті сайту заборонено")

    def _start(self, tag: str, _attrs: dict[str, str]) -> None:
        self._depth += 1
        if self._depth == 1:
            namespace, separator, local = tag.rpartition("|")
            if namespace not in {"", _NS} or local not in {"urlset", "sitemapindex"}:
                raise SitemapError("Непідтримуваний корінь XML карти сайту")
            if local == "sitemapindex" and not self._allow_index:
                raise SitemapError("Вкладений індекс карт сайту не підтримується")
            self._namespace = namespace + separator
            self._kind = local
        elif self._depth == 2:
            self._entry = tag == self._namespace + ("url" if self._kind == "urlset" else "sitemap")
        elif self._depth == 3 and self._entry and tag.startswith(self._namespace):
            local = tag[len(self._namespace):]
            if local in {"title", "name"} and self._kind == "urlset":
                local = "title"
            if local not in self._fields:
                if local == "loc":
                    self._field, self._field_limit = local, SITEMAP_URL_BYTES
                elif local == "lastmod":
                    self._field, self._field_limit = local, 40
                elif local == "title" and self._kind == "urlset":
                    self._field, self._field_limit = local, _TITLE_CHARS
        elif self._field is not None:
            # Поля прості: вкладена розмітка не є частиною назви чи адреси.
            self._discard_field()

    def _discard_field(self) -> None:
        self._field = None
        self._parts.clear()
        self._field_chars = 0

    def _text(self, value: str) -> None:
        if self._field is not None:
            self._field_chars += len(value)
            if self._field_chars > self._field_limit:
                self._discard_field()
            else:
                self._parts.append(value)

    def _end(self, _tag: str) -> None:
        if self._depth == 3 and self._field is not None:
            value = "".join(self._parts).strip()
            if value:
                self._fields[self._field] = value
            self._discard_field()
        elif self._depth == 2 and self._entry:
            self._emit()
            self._fields.clear()
            self._entry = False
        self._depth -= 1

    def _emit(self) -> None:
        if not (loc := self._fields.get("loc")):
            return
        is_recipe = self._kind == "urlset"
        url = _validate(loc, self._source, self._recipe_policy if is_recipe else self._map_policy)
        if url is None:
            return
        lastmod = self._fields.get("lastmod")
        if _date(lastmod) is None:
            lastmod = None
        payload = len(str(url.url)) + len(lastmod or "")
        if is_recipe:
            row = _recipe(url, self._fields.get("title"), lastmod)
            payload += len((row.title or "").encode()) + len(row.key.encode())
        else:
            row = SitemapSection(url, lastmod)
        if self.address_count >= self._address_limit:
            raise SitemapError("Перевищено межу адрес карти сайту")
        if self.payload_bytes + payload > self._payload_limit:
            raise SitemapError("Перевищено межу корисних даних карти сайту")
        self.address_count += 1
        self.payload_bytes += payload
        self._rows.append(row)

    def _parse(self, data: bytes, *, final: bool) -> None:
        if self._closed:
            raise SitemapError("Потік XML карти сайту вже закрито")
        try:
            if len(data) > SITEMAP_CHUNK_BYTES:
                raise SitemapError("Перевищено межу порції XML карти сайту")
            if self.parsed_bytes + len(data) > self._document_limit:
                raise SitemapError("Перевищено межу документа карти сайту")
            self.parsed_bytes += len(data)
            self._parser.Parse(data, final)
        except expat.ExpatError:
            self._closed = True
            self._rows.clear()
            raise SitemapError("Пошкоджений або неповний XML карти сайту") from None
        except SitemapError:
            self._closed = True
            self._rows.clear()
            raise

    def feed(self, data: bytes) -> list[SitemapSection | SitemapRecipe]:
        self._parse(data, final=False)
        rows, self._rows = self._rows, []
        return rows

    def finish(self) -> tuple[SitemapKind, list[SitemapSection | SitemapRecipe]]:
        self._parse(b"", final=True)
        self._closed = True
        assert self._kind is not None  # Expat прийняв документ з кореневим елементом.
        rows, self._rows = self._rows, []
        return self._kind, rows


def sitemap_priority(target: SitemapTarget) -> tuple[bool, bool, datetime]:
    path = target.url.url.path.casefold()
    return bool(_RECIPE_MAP.search(path)), bool(_UKRAINIAN_MAP.search(path)), _date(target.lastmod) or _MIN_DATE


class SitemapDiscovery:
    """Вибір XML-адрес (не читання) для одного пошуку на одному сайті."""

    def __init__(self, declared: Iterable[str], source: RecipeURLSource, policy: RecipeURLPolicy) -> None:
        self._pending: dict[RecipeURL, SitemapTarget] = {}
        self._requested: set[RecipeURL] = set()
        for value in declared:
            if (url := _validate(value.strip(), source, policy)) is not None:
                self._pending[url] = SitemapTarget(url, None, 0)

    def next_map(self) -> SitemapTarget | None:
        """Резервує одну спробу XML, включно з індексами та невдалими спробами."""
        if not self._pending or len(self._requested) >= SITEMAP_XML_REQUESTS:
            return None
        target = max(self._pending.values(), key=sitemap_priority)
        del self._pending[target.url]
        self._requested.add(target.url)
        return target

    def add_index(self, target: SitemapTarget, sections: Iterable[SitemapSection]) -> None:
        """Додає лише карти з успішно дочитаного індексу першого рівня."""
        if target.depth != 0:
            raise SitemapError("Вкладений індекс карт сайту не підтримується")
        for section in sections:
            if section.url in self._requested:
                continue
            previous = self._pending.get(section.url)
            if previous is None or (_date(section.lastmod) or _MIN_DATE) > (_date(previous.lastmod) or _MIN_DATE):
                self._pending[section.url] = SitemapTarget(
                    section.url, section.lastmod, previous.depth if previous is not None else 1,
                )


class SitemapMatcher:
    def __init__(self, query: str) -> None:
        self._terms = frozenset(filter(None, map(_transliterate, _words(query))))

    def matches(self, key: str) -> bool:
        if self._terms:
            for field in key.split("\n"):
                words = tuple(map(_transliterate, field.split()))
                if all(any(word.startswith(term) for word in words) for term in self._terms):
                    return True
        return False


def search_sitemap(query: str, recipes: Iterable[SitemapRecipe], *, sitemap_available: bool = True) -> SitemapSearch:
    """Шукає локально, не намагаючись з'ясувати назви чи повноту сайту запитами."""
    if not sitemap_available:
        return SitemapSearch((), "missing_sitemap")
    matcher = SitemapMatcher(query)
    coverage: SitemapCoverage = "no_searchable_entries"
    matches: dict[RecipeURL, SitemapRecipe] = {}
    for recipe in recipes:
        if not recipe.key:
            continue
        coverage = "limited"
        if recipe.url not in matches and matcher.matches(recipe.key):
            matches[recipe.url] = recipe
        if len(matches) == SITEMAP_SEARCH_RESULTS:
            break
    return SitemapSearch(tuple(matches.values()), coverage)
