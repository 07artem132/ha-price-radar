"""Перевірені HTTPS-адреси ресурсів і посилання на першоджерело рецептів."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from unicodedata import category, normalize
from urllib.parse import SplitResult, parse_qsl, quote, unquote, urlencode, urljoin, urlsplit

from yarl import URL

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PARAMETER = re.compile(r"[A-Za-z0-9_.~-]+")
_BAD_ESCAPE = re.compile(r"%(?![\da-fA-F]{2})", re.ASCII)
_AMBIGUOUS_PATH_ESCAPE = re.compile(r"%(?!20)[0-7][\da-fA-F]", re.ASCII)
_ESCAPE = re.compile(r"%[\da-fA-F]{2}", re.ASCII)
_LOCAL_SUFFIXES = (".localhost", ".localdomain", ".local", ".internal", ".home.arpa", ".onion")
_PATH_SAFE = "/-._~!$&'()*+,=:@"


class RecipeURLRejected(ValueError):
    """Причина для панелі без вмісту отриманої адреси."""


def _host(value: str) -> str:
    host = value.lower()
    labels = host.split(".")
    if (not value.isascii() or len(host) > 253 or len(labels) < 2
            or not labels[-1][:1].isalpha()
            or host == "home.arpa" or host.endswith(_LOCAL_SUFFIXES)
            or any(not _LABEL.fullmatch(label) or label.startswith("xn--") for label in labels)):
        raise RecipeURLRejected("Потрібен публічний домен без неоднозначного кодування")
    return host


@dataclass(frozen=True, slots=True)
class RecipeURLSource:
    host: str
    aliases: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", _host(self.host))
        object.__setattr__(self, "aliases", tuple(_host(alias) for alias in self.aliases))


@dataclass(frozen=True, slots=True)
class RecipeURLPolicy:
    path: re.Pattern[str]
    parameters: Mapping[str, re.Pattern[str]] = field(default_factory=dict)
    required_parameters: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True, init=False)
class RecipeURL:
    url: URL

    def __init__(
        self, value: str, source: RecipeURLSource, policy: RecipeURLPolicy, *, base: "RecipeURL | None" = None,
    ) -> None:
        object.__setattr__(self, "url", _validated_url(value, source, policy, base))


def _split(value: str) -> SplitResult:
    try:
        if (not value or len(value) > 2048 or len(value.encode()) > 2048 or "\\" in value
                or any(char.isspace() or category(char).startswith("C") for char in value)):
            raise ValueError
        return urlsplit(value)
    except ValueError:
        raise RecipeURLRejected("Некоректна або завелика адреса джерела") from None


def _profile_host(scheme: str, authority: str, source: RecipeURLSource) -> str:
    name, colon, port = authority.partition(":")
    if scheme != "https" or not name:
        raise RecipeURLRejected("Джерело має використовувати HTTPS")
    if colon and port != "443":
        raise RecipeURLRejected("Дозволено лише стандартний порт HTTPS")
    host = _host(name)
    if host != source.host and host not in source.aliases:
        raise RecipeURLRejected("Хост не належить до профілю сайту")
    return host


def _path(value: str) -> str:
    if "//" in value or _BAD_ESCAPE.search(value) or _AMBIGUOUS_PATH_ESCAPE.search(value):
        raise RecipeURLRejected("Неоднозначний шлях джерела")
    try:
        path = unquote(value, errors="strict")
    except UnicodeError:
        raise RecipeURLRejected("Неоднозначний шлях джерела") from None
    if (normalize("NFKC", path) != path or any(segment in (".", "..") for segment in path.split("/"))
            or any((not char.isalnum() and char not in _PATH_SAFE and char != " " if char.isascii()
                    else char.isspace() or category(char).startswith("C")) for char in path)):
        raise RecipeURLRejected("Неоднозначний шлях джерела")
    return path


def _query(value: str, policy: RecipeURLPolicy) -> str:
    if ";" in value or _BAD_ESCAPE.search(value):
        raise RecipeURLRejected("Неоднозначні параметри джерела")
    # Назви параметрів не потребують URL-кодування; не приймаємо закодованих псевдонімів.
    if value and any(not _PARAMETER.fullmatch(field.partition("=")[0]) for field in value.split("&")):
        raise RecipeURLRejected("Неоднозначні параметри джерела")
    try:
        pairs = parse_qsl(value, keep_blank_values=True, errors="strict")
    except UnicodeError:
        raise RecipeURLRejected("Неоднозначні параметри джерела") from None
    kept: dict[str, str] = {}
    for name, param in pairs:
        if (pattern := policy.parameters.get(name)) is None:
            continue
        if (name in kept or not pattern.fullmatch(param) or _ESCAPE.search(param)
                or any(category(char).startswith("C") for char in param)):
            raise RecipeURLRejected("Неоднозначні або недозволені параметри джерела")
        kept[name] = param
    if not policy.required_parameters <= kept.keys():
        raise RecipeURLRejected("Немає обов’язкового параметра джерела")
    return urlencode(sorted(kept.items()))


def _validated_url(value: str, source: RecipeURLSource, policy: RecipeURLPolicy, base: RecipeURL | None) -> URL:
    parts = _split(value)
    if not parts.scheme and not parts.netloc:
        if base is None or value.startswith("//"):
            raise RecipeURLRejected("Потрібна повна HTTPS-адреса джерела")
        _path(parts.path)  # До urljoin: він інакше прибере неоднозначні сегменти.
        parts = _split(urljoin(str(base.url), value))
    _profile_host(parts.scheme, parts.netloc, source)
    path = _path(parts.path or "/")
    if not policy.path.fullmatch(path):
        raise RecipeURLRejected("Шлях не дозволено профілем сайту")
    query = _query(parts.query, policy)
    return URL.build(scheme="https", host=source.host, path=quote(path, safe=_PATH_SAFE),
                     query_string=query, encoded=True)


def validate_recipe_url(
    value: str, source: RecipeURLSource, policy: RecipeURLPolicy, *, base: RecipeURL | None = None,
) -> RecipeURL:
    """Єдина перевірка для вставки, видачі, метаданих, карт, пошуку та фото."""
    return RecipeURL(value, source, policy, base=base)


def canonical_recipe_link(
    recipe: RecipeURL, source: RecipeURLSource, policy: RecipeURLPolicy, *,
    robots_host: str | None = None, canonical: str | None = None,
) -> str:
    """Підказки змінюють лише посилання, не адресу HTTP чи ключ страви."""
    if canonical:
        try:
            parts = _split(canonical)
            if validate_recipe_url(canonical, source, policy, base=recipe) == recipe:
                if parts.netloc:
                    return str(recipe.url.with_host(_profile_host(parts.scheme, parts.netloc, source)))
        except RecipeURLRejected:
            pass
    if robots_host:
        try:
            parts = _split(robots_host if "://" in robots_host else "https://" + robots_host)
            if parts.path in ("", "/") and not parts.query and not parts.fragment:
                return str(recipe.url.with_host(_profile_host(parts.scheme, parts.netloc, source)))
        except RecipeURLRejected:
            pass
    return str(recipe.url)
