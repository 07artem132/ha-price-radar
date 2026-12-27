"""Незалежний від HA формат стартового архіву D11/D12.

Маніфест читають після перевірки його підпису зовнішнім довіреним компонентом.
Перевірка формату й SHA-256 не встановлює ані підпису, ані актуальності випуску.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import gzip
import json
from pathlib import Path
from tempfile import TemporaryFile
from types import MappingProxyType
from urllib.parse import urlsplit
import zlib

from .bootstrap_records import (
    BootstrapError, card_record, code, daily_point, daily_record, day, digest, digits, fields, instant, integer, month,
    one_of, reference_entry, reference_record, statistical_record, text, web_url,
)
from .clock import KYIV
from .reference.storage import LOCAL_SOURCES, fact_digest

FORMAT = "price-radar-bootstrap"
VERSION = 1
MANIFEST_FILE = "manifest.json"
MAX_MANIFEST = 8 << 20
MAX_COMPRESSED = 256 << 20
MAX_EXPANDED = 512 << 20
MAX_LINE = 1 << 20
DEFAULT_ADMISSIONS = MappingProxyType({})  # G не підтвердив права на поширення жодного джерела.

_LEVELS = ("B", "C", "D", "E")
_FACTS = ("price", "reference", "comparison", "statistic", "tombstone")
_KINDS = ("dictionary", "product", *_FACTS)
_EVIDENCE = {
    "price": ("exact_public",), "product": ("exact_public",),
    "reference": ("exact_variant", "dated_source_file", "date_from_d3"),
    "tombstone": ("explicit_withdrawal",), "comparison": ("comparison_only",), "statistic": ("official_series",),
}
_CURRENCY = ("price", "reference", "comparison")


def canonical_json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def decode_json(data: bytes):
    def pairs(items):
        obj = {}
        for key, value in items:
            if key in obj:
                raise BootstrapError("duplicate_json_field")
            obj[key] = value
        return obj

    def bad_constant(_):
        raise BootstrapError("invalid_json_number")

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=bad_constant)
    except (ValueError, UnicodeError, RecursionError) as error:
        if isinstance(error, BootstrapError):
            raise
        raise BootstrapError("invalid_json") from None


@dataclass(frozen=True, slots=True)
class Admission:
    """Довірений сторонній до пакета допуск набору за D10 і автором.

    scopes: (chain, точний scope_id/source_scope, географія); для E chain = 'stat'.
    Для Minfin/Pereplata власний ключ D1 і origin мусять вже бути зареєстровані.
    """

    level: str
    source_url: str
    attribution: str
    permission: str
    rules_version: str
    scopes: tuple[tuple[str, str, str], ...]
    query_keys: tuple[str, ...] = ()

    @property
    def origin(self) -> str:
        return urlsplit(self.source_url).netloc

    def metadata(self) -> dict:
        return dict(level=self.level, source_url=self.source_url, attribution=self.attribution, permission=self.permission,
                    rules_version=self.rules_version, scopes=[list(scope) for scope in sorted(self.scopes)], query_keys=sorted(self.query_keys))


def read_admissions(data: bytes) -> Mapping[str, Admission]:
    """Окремий локальний файл дозволів оператора, ніколи не частина вибірки."""
    raw = decode_json(data)
    if not isinstance(raw, dict):
        raise BootstrapError("invalid_admissions")
    result = {}
    for source, row in raw.items():
        fields(row, "level source_url attribution permission rules_version scopes", "query_keys")
        if not isinstance(row["scopes"], list) or not isinstance(row.get("query_keys", []), list):
            raise BootstrapError("invalid_admission")
        scopes = []
        for scope in row["scopes"]:
            if not isinstance(scope, list) or len(scope) != 3:
                raise BootstrapError("invalid_admitted_scope")
            chain, identity, geography = scope
            scopes.append((code(chain), "*" if identity == "*" else digits(identity), code(geography)))
        if len({(chain, identity) for chain, identity, _ in scopes}) != len(scopes) or not scopes:
            raise BootstrapError("invalid_admitted_scope")
        admission = Admission(one_of(row["level"], *_LEVELS), web_url(row["source_url"]), text(row["attribution"]),
                              text(row["permission"]), code(row["rules_version"]), tuple(sorted(scopes)),
                              tuple(sorted({code(key) for key in row.get("query_keys", [])})))
        if admission.level == "C" and admission.origin != LOCAL_SOURCES.get(source):
            raise BootstrapError("unregistered_reference_source")
        result[code(source)] = admission
    return MappingProxyType(result)


@dataclass(frozen=True, slots=True)
class Record:
    level: str
    source: str
    geography: str
    input_sha256: str
    row_id: str
    rules_version: str
    evidence: str
    source_revision: int | None
    category: str | None
    record: dict

    @property
    def wire(self) -> dict:
        data = dict(level=self.level, source=self.source, geography=self.geography, input_sha256=self.input_sha256,
                    row_id=self.row_id, rules_version=self.rules_version, evidence=self.evidence,
                    source_revision=self.source_revision, category=self.category, record=self.record)
        if self.record["type"] in _CURRENCY:
            data["currency"] = "UAH"
        return data

    @property
    def key(self) -> tuple:
        row = self.record
        kind = row["type"]
        if kind == "product":
            return kind, row["product_key"]
        if kind == "price":
            return kind, row["product_key"], row["scope_id"], row["day"]
        if kind == "statistic":
            return kind, self.source, *(row[key] for key in ("measure", "series_code", "territory_code", "unit", "granularity", "period"))
        return (self.level, self.source, *(row[key] for key in ("chain", "gtin", "source_scope", "price_kind", "day")))

    @property
    def partition(self) -> tuple[str, str, str, str, str, str]:
        row = self.record
        kind = row["type"]
        if kind == "product":
            return kind, self.level, self.source, row["chain"], "all", "all"
        chain = row["product_key"].split(":", 1)[0] if kind == "price" else row.get("chain", "stat")
        period = row["period"] if kind == "statistic" else row["day"]
        # Відкликання завжди в окремій частині: категорії не можуть відфільтрувати маркери.
        return kind, self.level, self.source, chain, self.geography, period[:7]


def check_released(row: Record, released_on: date) -> None:
    record = row.record
    kind = record["type"]
    if kind == "product":
        observed = instant(record["last_seen"]).astimezone(KYIV).date()
    elif kind == "statistic":
        observed = day(record["period"] if record["granularity"] == "day" else record["period"] + "-01")
    else:
        observed = day(record["day"])
    if observed > released_on:
        raise BootstrapError("future_fact")


def parse_record(raw: dict, admissions: Mapping[str, Admission]) -> Record:
    fields(raw, "level source geography input_sha256 row_id rules_version evidence record", "source_revision category currency")
    source = code(raw["source"])
    level = one_of(raw["level"], *_LEVELS)
    if (admission := admissions.get(source)) is None or admission.level != level:
        raise BootstrapError("source_not_admitted")
    if raw["rules_version"] != admission.rules_version:
        raise BootstrapError("unapproved_rules_version")
    geography = code(raw["geography"])
    row = raw["record"]
    if not isinstance(row, dict):
        raise BootstrapError("invalid_record")
    kinds = {"B": ("product", "price"), "C": ("reference", "tombstone"), "D": ("comparison",), "E": ("statistic",)}
    kind = one_of(row.get("type"), *kinds[level])
    evidence = one_of(raw["evidence"], *_EVIDENCE[kind])
    if source == "pereplata" and kind == "reference" and evidence == "exact_variant":
        raise BootstrapError("requires_dated_pereplata_fact")
    if evidence == "date_from_d3" and source != "pereplata":
        raise BootstrapError("invalid_d3_source")
    if (kind in _CURRENCY and raw.get("currency") != "UAH") or (kind not in _CURRENCY and "currency" in raw):
        raise BootstrapError("not_uah")
    category = raw.get("category")
    if category is not None:
        code(category)
    source_revision = raw.get("source_revision")
    if level == "B":
        if source_revision is not None:
            raise BootstrapError("unexpected_source_revision")
        if kind == "product":
            result = card_record(row)
            allowed = geography == "all" and any(chain == result["chain"] for chain, _, _ in admission.scopes)
            category = result["category"]
        else:
            point = daily_point(row)
            if point.facts.from_mcp or point.watch_seen or not point.catalog_seen or point.facts.winner_source != "catalog":
                raise BootstrapError("not_public_catalog_observation")
            allowed = (point.product_key.split(":", 1)[0], point.scope_id, geography) in admission.scopes
            result = daily_record(point)
    else:
        integer(source_revision)
        if row.get("source") != source:
            raise BootstrapError("source_mismatch")
        if level == "E":
            result = statistical_record(row, origin=admission.origin, query_keys=admission.query_keys)
            allowed = ("stat", result["territory_code"], geography) in admission.scopes
        else:
            result = reference_record(row, origin=admission.origin, query_keys=admission.query_keys)
            allowed = (result["chain"], result["source_scope"], geography) in admission.scopes
        category = result.get("category")
    if not allowed:
        raise BootstrapError("scope_not_admitted")
    entry = Record(level, source, geography, digest(raw["input_sha256"]), digits(raw["row_id"]),
                   admission.rules_version, evidence, source_revision, category, result)
    if kind == "reference":
        fact_digest(reference_entry(entry, release_id="normalization").point)  # Ті самі обмеження D1, що й у БД.
    return entry


@dataclass(frozen=True, slots=True)
class Part:
    name: str
    kind: str
    level: str
    source: str
    chain: str
    geography: str
    month: str
    shard: int
    sha256: str
    compressed_bytes: int
    expanded_bytes: int
    rows: int
    categories: tuple[str, ...]
    has_uncategorized: bool
    depends_on: tuple[str, ...]

    @property
    def partition(self) -> tuple[str, str, str, str, str, str]:
        return self.kind, self.level, self.source, self.chain, self.geography, self.month

    @property
    def wire(self) -> dict:
        return dict(zip("kind level source chain geography month".split(), self.partition, strict=True),
                    name=self.name, shard=self.shard, sha256=self.sha256, compressed_bytes=self.compressed_bytes,
                    expanded_bytes=self.expanded_bytes, rows=self.rows, categories=list(self.categories),
                    has_uncategorized=self.has_uncategorized, depends_on=list(self.depends_on))


@dataclass(frozen=True, slots=True, order=True)
class CoverageGap:
    source: str
    chain: str
    geography: str
    month: str
    reason: str

    @property
    def wire(self) -> dict:
        return dict(source=self.source, chain=self.chain, geography=self.geography, month=self.month, reason=self.reason)


def coverage_gaps(raw, sources: Mapping[str, Admission]) -> tuple[CoverageGap, ...] | None:
    """Невідоме покриття залишається невідомим; прогалини ніколи не означають нульову ціну."""
    if raw == "unknown":
        return None
    if not isinstance(raw, list):
        raise BootstrapError("invalid_coverage")
    gaps = {}
    for item in raw:
        fields(item, "source chain geography month reason")
        source, chain, geography = (code(item[key]) for key in ("source", "chain", "geography"))
        if (admission := sources.get(source)) is None or not any(
                (chain, geography) == (admitted_chain, admitted_geo)
                for admitted_chain, _, admitted_geo in admission.scopes):
            raise BootstrapError("scope_not_admitted")
        period = month(item["month"])
        key = source, chain, geography, period
        if key in gaps:
            raise BootstrapError("duplicate_coverage_gap")
        gaps[key] = CoverageGap(*key, one_of(item["reason"], "not_collected", "partial", "source_unavailable"))
    return tuple(sorted(gaps.values()))


@dataclass(frozen=True, slots=True)
class Manifest:
    kind: str
    revision: int
    base_revision: int | None
    base_sha256: str | None
    head_sha256: str | None
    released_on: str
    schema_version: int
    taxonomy_version: str
    source_revisions: Mapping[str, int]
    source_bases: Mapping[str, int]
    sources: Mapping[str, Admission]
    parts: tuple[Part, ...]
    sha256: str
    gaps: tuple[CoverageGap, ...] | None = None


def dictionary_record(raw: dict, taxonomy_version: str) -> dict:
    fields(raw, "type taxonomy_version categories")
    if raw["type"] != "dictionary" or raw["taxonomy_version"] != taxonomy_version or not isinstance(raw["categories"], dict):
        raise BootstrapError("invalid_dictionary")
    return dict(type="dictionary", taxonomy_version=taxonomy_version,
                categories={code(key): text(label) for key, label in raw["categories"].items()})


def _ordered(values, check) -> tuple:
    if not isinstance(values, list):
        raise BootstrapError("invalid_list")
    result = tuple(check(value) for value in values)
    if result != tuple(sorted(set(result))):
        raise BootstrapError("noncanonical_list")
    return result


def _part_name(value) -> str:
    if not isinstance(value, str) or len(value) != 73 or not value.endswith(".jsonl.gz"):
        raise BootstrapError("invalid_part_name")
    digest(value[:-9])
    return value


def _parse_part(value: dict, sources, max_compressed: int, max_expanded: int) -> Part:
    fields(value, "name kind level source chain geography month shard sha256 compressed_bytes expanded_bytes rows categories has_uncategorized depends_on")
    name = _part_name(value["name"])
    sha = digest(value["sha256"])
    if name != f"{sha}.jsonl.gz":
        raise BootstrapError("part_name_hash_mismatch")
    kind = one_of(value["kind"], *_KINDS)
    level, source, chain, geography = (code(value[key].lower()) if key == "level" and isinstance(value[key], str)
                                       else code(value[key]) for key in ("level", "source", "chain", "geography"))
    level = level.upper()
    period = value["month"]
    shard = integer(value["shard"], minimum=0)
    if kind == "dictionary":
        if (level, source, chain, geography, period) != ("SHARED", "all", "all", "all", "all") or value["rows"] != 1 or shard:
            raise BootstrapError("invalid_dictionary_partition")
    else:
        one_of(level, *_LEVELS)
        if source not in sources or sources[source].level != level:
            raise BootstrapError("source_not_admitted")
        if kind == "product":
            if level != "B" or geography != "all" or period != "all":
                raise BootstrapError("invalid_card_partition")
        else:
            month(period)
            if {"price": "B", "reference": "C", "tombstone": "C", "comparison": "D", "statistic": "E"}[kind] != level:
                raise BootstrapError("invalid_fact_partition")
    compressed, expanded = integer(value["compressed_bytes"]), integer(value["expanded_bytes"])
    rows = integer(value["rows"])
    if (compressed > max_compressed or expanded > max_expanded or rows > expanded
            or type(value["has_uncategorized"]) is not bool):
        raise BootstrapError("part_limit")
    return Part(name, kind, level, source, chain, geography, period, shard, sha, compressed, expanded, rows,
                _ordered(value["categories"], code), value["has_uncategorized"], _ordered(value["depends_on"], _part_name))


def read_manifest(data: bytes, *, admissions: Mapping[str, Admission] = DEFAULT_ADMISSIONS,
                  max_schema_version: int, max_compressed: int = MAX_COMPRESSED, max_expanded: int = MAX_EXPANDED) -> Manifest:
    """Перевірка точних байтів маніфесту після окремої перевірки довіреного підпису."""
    if len(data) > MAX_MANIFEST:
        raise BootstrapError("manifest_limit")
    max_compressed, max_expanded = min(max_compressed, MAX_COMPRESSED), min(max_expanded, MAX_EXPANDED)
    raw = fields(decode_json(data), "format version kind revision base_revision base_sha256 head_sha256 released_on compatibility taxonomy_version sources source_revisions source_bases parts coverage")
    if raw["format"] != FORMAT or integer(raw["version"]) != VERSION:
        raise BootstrapError("unsupported_format")
    kind = one_of(raw["kind"], "snapshot", "delta")
    revision = integer(raw["revision"])
    base, base_sha, head_sha = raw["base_revision"], raw["base_sha256"], raw["head_sha256"]
    if kind == "delta":
        if integer(base) >= revision:
            raise BootstrapError("invalid_base_revision")
        digest(base_sha)
        digest(head_sha)
    elif base is not None or base_sha is not None or head_sha is not None:
        raise BootstrapError("unexpected_base_revision")
    released_on = day(raw["released_on"]).isoformat()
    compatibility = fields(raw["compatibility"], "schema_version observation_version")
    schema_version = integer(compatibility["schema_version"])
    if schema_version > max_schema_version or integer(compatibility["observation_version"]) != 1:
        raise BootstrapError("unsupported_schema")
    taxonomy_version = code(raw["taxonomy_version"])
    if any(not isinstance(raw[key], dict) for key in ("sources", "source_revisions", "source_bases")):
        raise BootstrapError("invalid_sources")
    sources = {}
    for source, metadata in raw["sources"].items():
        if (admission := admissions.get(source)) is None or metadata != admission.metadata():
            raise BootstrapError("source_not_admitted")
        sources[source] = admission
    revisions = {source: integer(value) for source, value in raw["source_revisions"].items()}
    if revisions.keys() != {source for source, admission in sources.items() if admission.level != "B"}:
        raise BootstrapError("invalid_source_revisions")
    bases = {source: integer(value) for source, value in raw["source_bases"].items()}
    if (kind == "snapshot" and bases) or any(source not in revisions or value > revisions[source] for source, value in bases.items()):
        raise BootstrapError("invalid_source_bases")
    if not isinstance(raw["parts"], list):
        raise BootstrapError("invalid_parts")
    parts = tuple(_parse_part(item, sources, max_compressed, max_expanded) for item in raw["parts"])
    names = {part.name: part for part in parts}
    dictionaries = [part for part in parts if part.kind == "dictionary"]
    partitions = {}
    for part in parts:
        partitions.setdefault(part.partition, []).append(part)
    if len(names) != len(parts) or len(dictionaries) != 1:
        raise BootstrapError("invalid_part_set")
    for group in partitions.values():
        if sorted(part.shard for part in group) != list(range(len(group))):
            raise BootstrapError("invalid_shard_sequence")
    dictionary = dictionaries[0]
    for part in parts:
        dependencies = [dictionary.name] if part.kind != "dictionary" else []
        if part.kind == "price":
            cards = partitions.get(("product", "B", part.source, part.chain, "all", "all"))
            if not cards:
                raise BootstrapError("missing_card_dependency")
            dependencies.extend(item.name for item in cards)
        if part.depends_on != tuple(sorted(dependencies)):
            raise BootstrapError("invalid_dependencies")
    coverage = fields(raw["coverage"], "represented_parts gaps")
    if type(coverage["represented_parts"]) is not int or coverage["represented_parts"] != sum(part.kind in _FACTS for part in parts):
        raise BootstrapError("invalid_coverage")
    gaps = coverage_gaps(coverage["gaps"], sources)
    return Manifest(kind, revision, base, base_sha, head_sha, released_on, schema_version, taxonomy_version,
                    MappingProxyType(revisions), MappingProxyType(bases), MappingProxyType(sources), parts, sha256(data).hexdigest(), gaps)


class _CompressedReader:
    def __init__(self, stream, limit: int):
        self.stream = stream
        self.limit = limit
        self.size = 0
        self.sha = sha256()

    def read(self, count: int = -1) -> bytes:
        data = self.stream.read(min(count, self.limit - self.size + 1) if count >= 0 else self.limit - self.size + 1)
        self.size += len(data)
        if self.size > self.limit:
            raise BootstrapError("compressed_size_mismatch")
        self.sha.update(data)
        return data


def _part_row(line: bytes, part: Part, manifest: Manifest, released_on: date) -> Record | dict:
    raw = decode_json(line)
    if part.kind == "dictionary":
        row = dictionary_record(raw, manifest.taxonomy_version)
        wire = row
    else:
        row = parse_record(raw, manifest.sources)
        check_released(row, released_on)
        wire = row.wire
        if row.partition != part.partition:
            raise BootstrapError("part_partition_mismatch")
        if row.source_revision is not None:
            if row.source_revision > manifest.source_revisions[row.source]:
                raise BootstrapError("unknown_source_revision")
            if manifest.kind == "delta" and row.source_revision <= manifest.source_bases.get(row.source, 0):
                raise BootstrapError("stale_delta_row")
    if canonical_json(wire) + b"\n" != line:
        raise BootstrapError("noncanonical_row")
    return row


@dataclass(frozen=True, slots=True)
class VerifiedPart:
    rows: Iterator[Record | dict]
    price_days: tuple[date, ...]


@contextmanager
def verify_part(path: Path, manifest: Manifest, part: Part, *, staging_dir: Path | None = None,
                cancelled: Callable[[], bool] | None = None) -> Iterator[VerifiedPart]:
    """Видає рядки й дні цін лише після повної перевірки частини.

    Ітератор діє в межах `with`. Споживач перевіряє залежності та атомарно
    активує дані з контрольною точкою. Не виконує мережевих або SQL операцій.
    """
    if part not in manifest.parts:
        raise BootstrapError("part_not_in_manifest")
    released_on = day(manifest.released_on)
    with TemporaryFile(dir=staging_dir) as staged:
        categories = set()
        price_days = set() if part.kind == "price" else None
        has_uncategorized = False
        size = count = 0
        previous = None
        try:
            with path.open("rb") as stream:
                compressed = _CompressedReader(stream, part.compressed_bytes)
                with gzip.GzipFile(fileobj=compressed, mode="rb") as payload:
                    while line := payload.readline(min(MAX_LINE, part.expanded_bytes - size) + 1):
                        if cancelled is not None and cancelled():
                            raise BootstrapError("part_cancelled")
                        size += len(line)
                        count += 1
                        if len(line) > MAX_LINE or size > part.expanded_bytes or count > part.rows:
                            raise BootstrapError("expanded_limit")
                        row = _part_row(line, part, manifest, released_on)
                        if isinstance(row, Record):
                            if previous is not None and row.key <= previous:
                                raise BootstrapError("duplicate_or_unordered_key")
                            previous = row.key
                            if price_days is not None:
                                price_days.add(row.record["day"])
                            if row.category is None:
                                has_uncategorized = True
                            else:
                                categories.add(row.category)
                        else:
                            categories.update(row["categories"])
                        staged.write(line)
            if compressed.size != part.compressed_bytes or compressed.sha.hexdigest() != part.sha256:
                raise BootstrapError("part_hash_or_size_mismatch")
            if count != part.rows or size != part.expanded_bytes:
                raise BootstrapError("part_row_count_or_size_mismatch")
            if tuple(sorted(categories)) != part.categories or has_uncategorized != part.has_uncategorized:
                raise BootstrapError("part_category_mismatch")
        except (gzip.BadGzipFile, EOFError, zlib.error):
            raise BootstrapError("bad_gzip") from None
        staged.seek(0)
        rows = (_part_row(line, part, manifest, released_on) for line in staged)
        yield VerifiedPart(rows, tuple(map(day, price_days)) if price_days else ())
