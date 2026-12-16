"""Чистий розбір структурованого рецепта; без HTTP, HTML у результаті чи виконання коду."""

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from decimal import Decimal, localcontext
from html.parser import HTMLParser
from typing import Literal

from .recipe_ingredients import Ingredient, parse_ingredient
from .recipe_measures import normalize_ingredient_text

_PAGE_LIMIT = 2 * 1024**2
_DEPTH_LIMIT = 64
_NAME_LIMIT = 200
_INGREDIENT_LIMIT = 500
_ROW_LIMIT = 100
_LOCATOR_LIMIT = 2048
_SCHEMA = ("http://schema.org/", "https://schema.org/")
_LEGACY = ("http://data-vocabulary.org/", "https://data-vocabulary.org/")
_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_INERT = frozenset({"script", "style", "template", "iframe", "textarea", "title", "noscript"})
_ROW_TAGS = frozenset({"li", "tr", "p", "div", "dd", "dt"})
_IMPLICIT_CLOSE = {
    "li": ({"li"}, {"ul", "ol", "menu"}),
    "td": ({"td", "th"}, {"tr", "table"}),
    "th": ({"td", "th"}, {"tr", "table"}),
    "tr": ({"tr"}, {"table", "thead", "tbody", "tfoot"}),
    "dd": ({"dd", "dt"}, {"dl"}),
    "dt": ({"dd", "dt"}, {"dl"}),
}
_PARAGRAPH_BREAKS = _ROW_TAGS | {"ul", "ol", "table", "section", "article", "h1", "h2", "h3", "hr"}
_PORTIONS = re.compile(r"([0-9]+(?:[.,][0-9]+)?)(?:\s*(?:порці(?:я|ї|й|ю|ями)|servings?|portions?))?", re.I)
_PART = r"[0-9]+(?:[.,][0-9]+)?"
_DURATION = re.compile(rf"P(?:(?P<week>{_PART})W|(?:(?P<day>{_PART})D)?"
                       rf"(?:T(?:(?P<hour>{_PART})H)?(?:(?P<minute>{_PART})M)?(?:(?P<second>{_PART})S)?)?)")
_NON_TEXT = re.compile(r"[\x00-\x08\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff]")
_FIELDS = frozenset({"name", "recipeIngredient", "ingredient", "image", "photo", "url", "contentUrl",
                     "recipeYield", "totalTime", "prepTime", "cookTime", "amount"})

TimeKind = Literal["total", "prep", "cook"]
Issue = Literal["page_too_large", "invalid_encoding", "name_too_long", "ingredient_too_long", "too_many_ingredients"]


@dataclass(frozen=True, slots=True)
class RecipeTime:
    kind: TimeKind
    seconds: Decimal


@dataclass(frozen=True, slots=True)
class ParsedRecipe:
    dish_key: str
    name: str
    ingredients: tuple[Ingredient, ...]
    servings: Decimal | None
    times: tuple[RecipeTime, ...]
    image_candidates: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RecipePage:
    recipes: tuple[ParsedRecipe, ...] = ()
    issues: tuple[Issue, ...] = ()
    canonical: str | None = None


class _PlainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.inert: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _INERT:
            self.inert.append(tag)
        elif not self.inert and (tag in _PARAGRAPH_BREAKS or tag == "br"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.inert:
            if tag == self.inert[-1]:
                self.inert.pop()
        elif tag in _PARAGRAPH_BREAKS:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.inert:
            self.parts.append(data)


def _plain(value: str) -> str:
    if "<" in value or "&" in value:
        parser = _PlainText()
        parser.feed(value)
        parser.close()
        value = "".join(parser.parts)
    return _normalize_text(value)


def _normalize_text(value: str) -> str:
    return " ".join(_NON_TEXT.sub(" ", value).split())


@dataclass(slots=True)
class _Node:
    tag: str
    props: frozenset[str]
    scope: bool
    value: str | None
    capture: bool
    children: list["_Node | str"] = field(default_factory=list)

    def _text_parts(self) -> Iterator[str]:
        if self.value is not None:
            yield _plain(self.value)
            return
        for child in self.children:
            if isinstance(child, str):
                yield child
            elif not child.scope:
                if child.tag in _PARAGRAPH_BREAKS or child.tag == "br":
                    yield " "
                yield from child._text_parts()
                if child.tag in _PARAGRAPH_BREAKS:
                    yield " "

    def text(self) -> str:
        return _normalize_text("".join(self._text_parts()))

    def locator(self) -> str | None:
        return _locator(self.value if self.value is not None else self.text())


def _properties(root: _Node) -> Iterator[_Node]:
    for child in root.children:
        if isinstance(child, _Node):
            if child.props:
                yield child
            if not child.scope and "ingredient" not in child.props:
                yield from _properties(child)


def _legacy_rows(ingredient: _Node) -> Iterator[tuple[str, bool]]:
    """Границі рядків важливіші за порядок полів у документі."""
    fields: dict[str, str] = {}
    ambiguous = saw_fields = False

    def flush() -> Iterator[tuple[str, bool]]:
        nonlocal ambiguous
        if not ambiguous and (name := fields.get("name")):
            amount = fields.get("amount")
            yield (f"{name} — {amount}", False) if amount else (name, True)
        fields.clear()
        ambiguous = False

    def scan(node: _Node) -> Iterator[tuple[str, bool]]:
        nonlocal ambiguous, saw_fields
        for child in node.children:
            if not isinstance(child, _Node):
                continue
            if not child.scope and (props := child.props & {"name", "amount"}):
                saw_fields = True
                for prop in props:
                    if prop in fields:
                        ambiguous = True
                    fields[prop] = child.text()
            elif not child.scope:
                if child.tag in _ROW_TAGS or child.tag == "br":
                    yield from flush()
                    yield from scan(child)
                    yield from flush()
                else:
                    yield from scan(child)

    yield from scan(ingredient)
    yield from flush()
    if not saw_fields and not ingredient.scope:
        yield ingredient.text(), False


def _locator(value: object) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= _LOCATOR_LIMIT:
        value = value.strip()
        if value and not any(ord(char) < 32 or 127 <= ord(char) < 160 or 0xD800 <= ord(char) <= 0xDFFF
                             for char in value):
            return value
    return None


def _images(value: object, depth: int = 0) -> Iterator[str]:
    if depth == _DEPTH_LIMIT:
        return
    if isinstance(value, list):
        for item in value:
            yield from _images(item, depth + 1)
    elif isinstance(value, dict):
        for prop in ("contentUrl", "url"):
            yield from _images(value.get(prop), depth + 1)
    elif locator := _locator(value):
        yield locator


def _servings(value: object) -> tuple[Decimal | None, tuple[str, ...]]:
    labels = []
    portions = set()
    for item in value if isinstance(value, list) else (value,):
        if type(item) not in (str, int, Decimal):
            continue
        label = _plain(str(item))
        if not label or len(label) > _NAME_LIMIT:
            continue
        labels.append(label.casefold())
        if match := _PORTIONS.fullmatch(label):
            quantity = Decimal(match[1].replace(",", "."))
            if quantity > 0:
                portions.add(quantity)
    return (portions.pop() if len(portions) == 1 else None, tuple(sorted(set(labels))))


def _time(value: object) -> Decimal | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    text = value.strip()
    if not (match := _DURATION.fullmatch(text)) or not match.lastgroup or text.endswith("T"):
        return None
    parts = match.groupdict()
    # Дробовою може бути тільки остання зазначена частина тривалості.
    if any(part and ("." in part or "," in part) for key, part in parts.items() if key != match.lastgroup):
        return None
    with localcontext() as context:
        context.prec = 70  # До 64 вхідних символів плюс перерахунок тижнів у секунди.
        return sum(Decimal(part.replace(",", ".")) * factor for part, factor in zip(
            parts.values(), (604800, 86400, 3600, 60, 1), strict=True
        ) if part is not None)


def _times(total: object, prep: object, cook: object) -> tuple[RecipeTime, ...]:
    if (seconds := _time(total)) is not None:
        return (RecipeTime("total", seconds),)
    result = []
    for kind, value in (("prep", prep), ("cook", cook)):
        if (seconds := _time(value)) is not None:
            result.append(RecipeTime(kind, seconds))
    return tuple(result)


@dataclass(slots=True)
class _Candidate:
    name: str
    rows: tuple[tuple[str, bool], ...]
    servings: Decimal | None
    yield_labels: tuple[str, ...]
    times: tuple[RecipeTime, ...]
    images: tuple[str, ...]
    identifier: str | None

    def fingerprint(self) -> str:
        normalized = normalize_ingredient_text
        # Еквівалентні позначення порцій мають однаковий ключ.
        if self.servings is not None:
            numerator, denominator = self.servings.as_integer_ratio()
            recipe_yield = (numerator, denominator)
        else:
            recipe_yield = self.yield_labels
        fields = (normalized(self.name).casefold(), recipe_yield,
                  sorted((normalized(row).casefold(), missing) for row, missing in self.rows))
        return hashlib.sha256(json.dumps(fields, ensure_ascii=True).encode()).hexdigest()

    def recipe(self, key: str) -> ParsedRecipe:
        ingredients = []
        for row, missing in self.rows:
            parsed = parse_ingredient(row)
            if missing:
                parsed = replace(parsed, quantity=None, unit=None, clarification="missing_quantity")
            ingredients.append(parsed)
        return ParsedRecipe(key, self.name, tuple(ingredients), self.servings, self.times, self.images)


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.json_recipes: list[_Candidate] = []
        self.roots: list[tuple[_Node, bool, str | None]] = []
        self.issues: dict[Issue, None] = {}
        self.stack: list[_Node] = []
        self.inert: list[str] = []
        self.overflow = 0
        self.json_parts: list[str] | None = None
        self.canonical: str | None = None

    def _candidate(self, name, rows, recipe_yield, times, images, identifier) -> _Candidate | None:
        if len(name) > _NAME_LIMIT:
            self.issues["name_too_long"] = None
            return None
        if not name:
            return None
        cleaned = []
        for count, (row, missing) in enumerate(rows, 1):
            if count > _ROW_LIMIT:
                self.issues["too_many_ingredients"] = None
                return None
            if len(row) > _INGREDIENT_LIMIT:
                self.issues["ingredient_too_long"] = None
                return None
            if row:
                cleaned.append((row, missing))
        if not cleaned:
            return None
        servings, labels = _servings(recipe_yield)
        return _Candidate(name, tuple(cleaned), servings, labels, _times(*times), tuple(dict.fromkeys(images)), identifier)

    def _read_json(self, value: str) -> None:
        try:
            document = json.loads(value, parse_float=Decimal)
        except (ValueError, RecursionError, ArithmeticError):
            return
        for block in _recipe_objects(document):
            name = block.get("name")
            rows = block.get("recipeIngredient")
            if not isinstance(name, str) or not isinstance(rows, list):
                continue
            if len(rows) > _ROW_LIMIT:
                self.issues["too_many_ingredients"] = None
                continue
            if not all(isinstance(row, str) for row in rows):
                continue
            candidate = self._candidate(
                _plain(name), ((_plain(row), False) for row in rows), block.get("recipeYield"),
                (block.get("totalTime"), block.get("prepTime"), block.get("cookTime")),
                _images(block.get("image")), _locator(block.get("@id")),
            )
            if candidate:
                self.json_recipes.append(candidate)

    def microdata(self) -> Iterator[_Candidate]:
        for root, legacy, identifier in self.roots:
            props: dict[str, list[_Node]] = {}
            for node in _properties(root):
                for prop in node.props:
                    props.setdefault(prop, []).append(node)

            def texts(prop: str) -> Iterator[str]:
                for node in props.get(prop, ()):
                    if not node.scope and (value := node.text()):
                        yield value

            def rows() -> Iterator[tuple[str, bool]]:
                if legacy:
                    for node in props.get("ingredient", ()):
                        yield from _legacy_rows(node)
                else:
                    for node in props.get("recipeIngredient", ()):
                        yield node.text() if not node.scope else "", False

            def images() -> Iterator[str]:
                for node in props.get("photo" if legacy else "image", ()):
                    if node.scope:
                        for prop in _properties(node):
                            if not prop.scope and prop.props & {"url", "contentUrl"} and (url := prop.locator()):
                                yield url
                    elif url := node.locator():
                        yield url

            candidate = self._candidate(
                next(texts("name"), ""), rows(), list(texts("recipeYield")),
                tuple(next(texts(prop), None) for prop in ("totalTime", "prepTime", "cookTime")), images(), identifier,
            )
            if candidate:
                yield candidate

    def _close(self, tags, barriers=()):
        for index in range(len(self.stack) - 1, -1, -1):
            tag = self.stack[index].tag
            if tag in tags:
                del self.stack[index:]
                return
            if tag in barriers:
                return

    def handle_starttag(self, tag, attrs):
        if self.inert:
            if tag in _INERT:
                self.inert.append(tag)
            return
        attributes = dict(attrs)
        if (tag == "link" and self.canonical is None and attributes.get("href")
                and "canonical" in (attributes.get("rel") or "").lower().split()):
            self.canonical = attributes["href"]
        if tag in _INERT:
            self.inert.append(tag)
            if tag == "script" and (attributes.get("type") or "").strip().lower() == "application/ld+json":
                self.json_parts = []
            return
        if self.overflow:
            self.overflow += tag not in _VOID
            return
        if tag in _PARAGRAPH_BREAKS:
            self._close({"p"}, {"div", "li", "tr", "section", "article"})
        if tag in _IMPLICIT_CLOSE:
            self._close(*_IMPLICIT_CLOSE[tag])
        scope = "itemscope" in attributes
        kind = _micro_kind(attributes.get("itemtype")) if scope else None
        if not (self.stack or kind):
            return
        if len(self.stack) == _DEPTH_LIMIT and not kind:
            self.overflow = int(tag not in _VOID)
            return
        if kind and len(self.stack) == _DEPTH_LIMIT:
            self.stack.clear()
        props = _FIELDS.intersection((attributes.get("itemprop") or "").split())
        value = next((attributes[attr] for attr in ("content", "datetime", "src", "href", "value")
                      if attributes.get(attr) is not None), None)
        node = _Node(tag, props, scope, value, bool(props) or bool(self.stack and self.stack[-1].capture))
        if self.stack:
            self.stack[-1].children.append(node)
        if kind:
            self.roots.append((node, kind == "legacy", _locator(attributes.get("itemid"))))
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.inert:
            if tag == self.inert[-1]:
                self.inert.pop()
                if self.json_parts is not None and tag == "script":
                    self._read_json("".join(self.json_parts))
                    self.json_parts = None
            return
        if self.overflow:
            self.overflow -= tag not in _VOID
        elif self.stack and tag not in _VOID:
            self._close({tag})

    def handle_data(self, data):
        if self.json_parts is not None:
            self.json_parts.append(data)
        elif not (self.overflow or self.inert) and self.stack and self.stack[-1].capture:
            self.stack[-1].children.append(data)


def _micro_kind(types: str | None) -> str | None:
    for value in (types or "").split():
        if any(value == prefix + "Recipe" for prefix in _SCHEMA):
            return "schema"
        if any(value == prefix + "Recipe" for prefix in _LEGACY):
            return "legacy"
    return None


def _recipe_objects(value: object, depth: int = 0) -> Iterator[dict]:
    if depth == _DEPTH_LIMIT:
        return
    if isinstance(value, dict):
        types = value.get("@type")
        if any(isinstance(item, str) and (item == "Recipe" or _micro_kind(item) == "schema")
               for item in (types if isinstance(types, list) else (types,))):
            yield value
        for key, child in value.items():
            if key not in {"@context", "@type"} and isinstance(child, (dict, list)):
                yield from _recipe_objects(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            if isinstance(child, (dict, list)):
                yield from _recipe_objects(child, depth + 1)


def _unique_recipes(candidates: list[_Candidate]) -> Iterator[ParsedRecipe]:
    # Повторення того самого блоку з тим самим ідентифікатором не є конфліктом.
    fingerprints = [candidate.fingerprint() for candidate in candidates]
    ids: dict[str, set[str]] = {}
    for candidate, fingerprint in zip(candidates, fingerprints, strict=True):
        if candidate.identifier is not None:
            ids.setdefault(candidate.identifier, set()).add(fingerprint)
    unique_ids: dict[str, set[str]] = {}
    for identifier, entries in ids.items():
        if len(entries) == 1:
            unique_ids.setdefault(next(iter(entries)), set()).add(identifier)
    seen = set()
    for candidate, fingerprint in zip(candidates, fingerprints, strict=True):
        valid_ids = unique_ids.get(fingerprint)
        if not valid_ids:
            key = f"sha256:{fingerprint}"
        else:
            identifier = candidate.identifier
            if identifier not in valid_ids:
                if len(valid_ids) > 1:
                    continue
                identifier = next(iter(valid_ids))
            key = "id:" + hashlib.sha256(identifier.encode()).hexdigest()
        if key not in seen:
            seen.add(key)
            yield candidate.recipe(key)


def parse_recipe_page(body: bytes | str) -> RecipePage:
    """Видобути окремі страви. Адреси фото — неперевірені кандидати, не посилання для показу."""
    if len(body) > _PAGE_LIMIT:
        return RecipePage(issues=("page_too_large",))
    try:
        if isinstance(body, bytes):
            text = body.decode("utf-8-sig")
        else:
            if not body.isascii() and len(body.encode()) > _PAGE_LIMIT:
                return RecipePage(issues=("page_too_large",))
            text = body
    except UnicodeError:
        return RecipePage(issues=("invalid_encoding",))
    parser = _PageParser()
    parser.feed(text)
    parser.close()
    recipes = tuple(_unique_recipes(parser.json_recipes + list(parser.microdata())))
    return RecipePage(recipes, tuple(parser.issues), parser.canonical)
