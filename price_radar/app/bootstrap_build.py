"""Офлайн-збірка локального кандидата D11 з дозволеної публічної вибірки."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from hashlib import sha256
import gzip
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .bootstrap import (
    DEFAULT_ADMISSIONS, FORMAT, MANIFEST_FILE, MAX_COMPRESSED, MAX_EXPANDED, MAX_LINE, VERSION,
    Admission, Manifest, Part, Record, canonical_json, check_released, coverage_gaps, decode_json, dictionary_record, parse_record,
    read_manifest, reference_entry, verify_part,
)
from .bootstrap_records import (
    BootstrapError, code, daily_point, daily_record, day, digest, digits, fields, instant, integer, numeric, one_of,
)
from .bootstrap_store import SIGNATURE_FILE, check_signature, read_manifest_bytes
from .history.contract import DailyPoint, daily_rank, merge_daily
from .reference.storage import fact_digest


@dataclass(frozen=True, slots=True)
class Rejection:
    line: int
    reason: str


@dataclass(frozen=True, slots=True)
class BuildResult:
    snapshot: Manifest
    delta: Manifest | None
    rejected: tuple[Rejection, ...]


def normalize_own_observations(rows: Iterable[tuple[str, dict]]) -> tuple[tuple[DailyPoint, ...], tuple[tuple, ...]]:
    """S4 контракт 0.2 для A/B. A підтримується лише локально, не у публічній збірці."""
    by_key = defaultdict(list)
    for level, row in rows:
        one_of(level, "A", "B")
        point = daily_point(row)
        if level == "B" and (point.facts.from_mcp or point.facts.winner_source != "catalog" or point.watch_seen):
            raise BootstrapError("not_public_catalog_observation")
        by_key[point.key].append(point)
    result, conflicts = [], []
    for key, points in sorted(by_key.items()):
        top_rank = max(daily_rank(point.facts) for point in points)
        winners = [point for point in points if daily_rank(point.facts) == top_rank]
        if any(point.facts != winners[0].facts for point in winners):
            conflicts.append(key)
            continue
        winner = winners[0]
        for point in points:
            winner = merge_daily(winner, point).point
        result.append(winner)
    return tuple(result), tuple(conflicts)


def _d3_rows(raw: dict, row: dict):
    # Початкова відповідь не залишає процесу й ніколи не потрапляє у звіт або пакет.
    from .reference.pereplata import parse_pereplata, pereplata_query

    fields(raw, "level source geography input_sha256 row_id rules_version evidence source_revision record", "category currency")
    fields(row, "type gtin city fetched_at body", "category")
    if (not isinstance(row["body"], str) or not isinstance(row["gtin"], str)
            or (row["city"] is not None and not isinstance(row["city"], str))):
        raise BootstrapError("invalid_pereplata_snapshot")
    query = pereplata_query(row["gtin"], row["city"])
    if raw["geography"] != query.source_scope.split(":", 1)[1]:
        # Для D3 geography має публічний slug міста/країни, а не запитану адресу.
        raise BootstrapError("scope_not_admitted")
    result = parse_pereplata(row["body"], query, instant(row["fetched_at"]))
    checksum = sha256(row["body"].encode("utf-8")).hexdigest()
    for point in result.points:
        record = dict(type="reference", source=point.source, chain=point.chain, gtin=point.gtin, day=point.day.isoformat(),
                      source_scope=point.source_scope, price_kind=point.price_kind, price=numeric(point.price),
                      old_price=numeric(point.old_price) if point.old_price is not None else None,
                      promo=point.promo, promo_until=point.promo_until.isoformat() if point.promo_until else None,
                      region=point.region, source_url=point.source_url, fetched_at=point.fetched_at.isoformat(),
                      source_updated_at=point.source_updated_at.isoformat() if point.source_updated_at else None,
                      category=row.get("category"))
        yield dict(raw, input_sha256=checksum, row_id=f"{digits(raw['row_id'])}:{point.chain}",
                   evidence="date_from_d3", currency="UAH", record=record), None
    for diagnostic in result.diagnostics:
        yield None, diagnostic.reason


def _rank(entry: Record):
    row = entry.record
    if row["type"] == "price":
        return daily_rank(daily_point(row).facts)
    if row["type"] == "product":
        return instant(row["last_seen"])
    return entry.source_revision, row["type"] == "tombstone"


def _fact(entry: Record):
    row = entry.record
    if row["type"] == "reference":
        # Оригінальний час отримання та контрольний SHA не є фактами ціни.
        return fact_digest(reference_entry(entry, release_id="normalization").point), row["category"]
    if row["type"] == "price":
        return daily_point(row).facts
    return {key: value for key, value in row.items() if key not in {"fetched_at", "source_updated_at"}}


def _read_base(path: Path, admissions: Mapping[str, Admission], schema_version: int, key: Ed25519PublicKey):
    data = read_manifest_bytes(path / MANIFEST_FILE)
    check_signature(data, path / SIGNATURE_FILE, key)
    manifest = read_manifest(data, admissions=admissions, max_schema_version=schema_version)
    if manifest.kind != "snapshot":
        raise BootstrapError("base_requires_snapshot")
    rows = {}
    for part in manifest.parts:
        with verify_part(path / part.name, manifest, part) as verified:
            for entry in verified.rows:
                if isinstance(entry, Record):
                    if entry.key in rows:
                        raise BootstrapError("duplicate_base_key")
                    rows[entry.key] = entry
    return manifest, rows


def _winner(choices, previous, rejected):
    if previous is not None:
        choices = [*choices, (0, previous)]
    for _, row in choices:
        if (row.source, row.geography) != (choices[0][1].source, choices[0][1].geography):
            for line, _ in choices:
                if line:
                    rejected.append(Rejection(line, "conflicting_source_or_geography"))
            return previous
    by_rank = defaultdict(list)
    for item in choices:
        by_rank[_rank(item[1])].append(item)
    winners = None
    for rank in sorted(by_rank, reverse=True):
        ranked = by_rank[rank]
        old = next((entry for line, entry in ranked if not line), None)
        sample = old or ranked[0][1]
        if any(_fact(entry) != _fact(sample) for _, entry in ranked):
            for line, entry in ranked:
                if line and (old is None or _fact(entry) != _fact(old)):
                    rejected.append(Rejection(line, "equal_rank_conflict"))
            if winners is None and old is None:
                return previous  # Не обирати випадковий факт або довільно понижувати ранг.
        if winners is None:
            winners = old or min((entry for _, entry in ranked), key=lambda entry: canonical_json(entry.wire))
    return winners


def _withdrawals(raw, source_revisions, base, previous, candidates, admissions,
                 archived, schema_version, verification_key):
    if not isinstance(raw, list):
        raise BootstrapError("invalid_withdrawals")
    seen = set()
    for item in raw:
        fields(item, "source revision row_id")
        source, target, row_id = code(item["source"]), integer(item["revision"]), digits(item["row_id"])
        revision = source_revisions.get(source, 0)
        latest = base.source_revisions.get(source, 0) if base else 0
        identity = source, target
        if (identity in seen or source not in admissions or admissions[source].level != "C"
                or not target <= latest < revision):
            raise BootstrapError("invalid_withdrawal_revision")
        seen.add(identity)
        input_sha = sha256(canonical_json(item)).hexdigest()
        origin = previous
        if target != latest:
            if not archived or identity not in archived:
                raise BootstrapError("withdrawal_requires_historical_snapshot")
            original, origin = _read_base(Path(archived[identity]), admissions, schema_version, verification_key)
            if (original.source_revisions.get(source) != target or original.revision >= base.revision
                    or original.released_on >= base.released_on):
                raise BootstrapError("invalid_withdrawal_snapshot")
        for key, entry in origin.items():
            if entry.source != source or entry.source_revision != target or entry.record["type"] != "reference":
                continue
            active = previous.get(key)
            if active is None or active.source != source or active.geography != entry.geography:
                raise BootstrapError("historical_snapshot_not_in_base")
            record = {name: entry.record[name] for name in ("source", "chain", "gtin", "source_scope", "price_kind", "day")}
            record["type"] = "tombstone"
            marker = replace(entry, record=record, input_sha256=input_sha, row_id=row_id,
                             evidence="explicit_withdrawal", source_revision=revision, category=None)
            candidates[key].append((-1, marker))


# MAX_LINE caps individual rows; the independent byte cap bounds shards even when rows are wide.
_SHARD_BYTES = 16 << 20
_SHARD_ROWS = 32_768


def _payload_groups(entries):
    batch = []
    size = 0
    for entry in entries:
        line = canonical_json(entry.wire if isinstance(entry, Record) else entry) + b"\n"
        if len(line) > MAX_LINE:
            raise BootstrapError("expanded_limit")
        if batch and (size + len(line) > _SHARD_BYTES or len(batch) == _SHARD_ROWS):
            yield batch
            batch = []
            size = 0
        batch.append((entry, line))
        size += len(line)
    if batch:
        yield batch


def _write_part(path, partition, shard, entries, depends_on):
    categories = set()
    count = expanded = 0
    uncategorized = False
    working = path / ".part.tmp"
    with working.open("wb") as stream:
        with gzip.GzipFile(fileobj=stream, filename="", mode="wb", mtime=0, compresslevel=6) as archive:
            for entry, line in entries:
                if isinstance(entry, Record):
                    if entry.category is None:
                        uncategorized = True
                    else:
                        categories.add(entry.category)
                else:
                    categories.update(entry["categories"])
                count += 1
                expanded += len(line)
                if len(line) > MAX_LINE or expanded > MAX_EXPANDED:
                    raise BootstrapError("expanded_limit")
                archive.write(line)
    compressed = working.stat().st_size
    if compressed > MAX_COMPRESSED:
        raise BootstrapError("compressed_limit")
    with working.open("rb") as stream:
        checksum = sha256()
        while chunk := stream.read(1 << 20):
            checksum.update(chunk)
    checksum = checksum.hexdigest()
    name = f"{checksum}.jsonl.gz"
    working.rename(path / name)
    return Part(name, *partition, shard, checksum, compressed, expanded, count, tuple(sorted(categories)), uncategorized,
                tuple(sorted(depends_on)))


def _write_package(path, *, kind, release, base, head_sha, admissions, source_revisions, rows, dictionary, gaps, signing_key):
    path.mkdir()
    common = _write_part(path, ("dictionary", "SHARED", "all", "all", "all", "all"), 0,
                         next(_payload_groups((dictionary,))), ())
    by_partition = defaultdict(list)
    for row in rows:
        by_partition[row.partition].append(row)
    cards = {}
    parts = [common]
    for keys, entries in sorted(by_partition.items(), key=lambda pair: (pair[0][0] != "product", pair[0])):
        kind_of_part, _, source, chain, _, _ = keys
        deps = [common.name]
        if kind_of_part == "price":
            deps.extend(part.name for part in cards[source, chain])
        group = [_write_part(path, keys, shard, payload, deps)
                 for shard, payload in enumerate(_payload_groups(sorted(entries, key=lambda row: row.key)))]
        if kind_of_part == "product":
            cards[source, chain] = group
        parts.extend(group)
    source_ids = {part.source for part in parts if part.kind != "dictionary"} | source_revisions.keys()
    for gap in gaps or ():
        if admissions[gap.source].level != "B" and gap.source not in source_revisions:
            raise BootstrapError("unknown_source_revision")
        source_ids.add(gap.source)
    used = {source: admissions[source] for source in sorted(source_ids)}
    payload = dict(format=FORMAT, version=VERSION, kind=kind, revision=release["revision"],
                   base_revision=base.revision if base else None, base_sha256=base.sha256 if base else None,
                   head_sha256=head_sha,
                   released_on=release["released_on"], compatibility=dict(schema_version=release["schema_version"], observation_version=1),
                   taxonomy_version=dictionary["taxonomy_version"], sources={source: value.metadata() for source, value in used.items()},
                   source_revisions=source_revisions, source_bases=dict(base.source_revisions) if base else {},
                   parts=[part.wire for part in parts],
                   coverage=dict(represented_parts=sum(part.month != "all" for part in parts),
                                 gaps="unknown" if gaps is None else [item.wire for item in gaps]))
    data = canonical_json(payload) + b"\n"
    manifest = read_manifest(data, admissions=admissions, max_schema_version=release["schema_version"])
    (path / MANIFEST_FILE).write_bytes(data)
    (path / SIGNATURE_FILE).write_bytes(signing_key.sign(data))
    return manifest


def build_release(data: bytes, output: Path, *, signing_key: Ed25519PrivateKey,
                  admissions: Mapping[str, Admission] = DEFAULT_ADMISSIONS, base_directory: Path | None = None,
                  withdrawal_snapshots: Mapping[tuple[str, int], Path] | None = None) -> BuildResult:
    """Вхід `price-radar-public-selection` v1, з окремими допусками оператора.

    `base_directory` — попередній повний каталог `snapshot/`, не резервна копія HA.
    Вхід містить лише приріст/виправлення; відсутність ключа нічого не видаляє.
    Створює `snapshot/`, а з базою — також `delta/`. Для відкликання старої ревізії
    оператор надає збережений знімок її випуску за ключем (джерело, ревізія).
    Підписує точні байти обох маніфестів і перевіряє базові знімки тим самим ключем.
    """
    release = fields(decode_json(data), "format version revision released_on schema_version taxonomy_version categories source_revisions records",
                     "withdraw_releases coverage_gaps")
    if release["format"] != "price-radar-public-selection" or integer(release["version"]) != 1:
        raise BootstrapError("not_public_selection")
    revision = integer(release["revision"])
    released_on = day(release["released_on"])
    schema_version = integer(release["schema_version"])
    dictionary = dictionary_record(dict(type="dictionary", taxonomy_version=code(release["taxonomy_version"]),
                                        categories=release["categories"]), release["taxonomy_version"])
    if not isinstance(release["source_revisions"], dict) or not isinstance(release["records"], list):
        raise BootstrapError("invalid_public_selection")
    output = Path(output)
    if output.exists():
        raise BootstrapError("output_exists")
    key = signing_key.public_key()
    current, previous = (None, {}) if base_directory is None else _read_base(Path(base_directory), admissions, schema_version, key)
    source_revisions = dict(current.source_revisions) if current else {}
    if current and (revision <= current.revision or released_on <= date.fromisoformat(current.released_on)):
        raise BootstrapError("non_monotonic_release")
    for source, value in release["source_revisions"].items():
        if source not in admissions or admissions[source].level == "B":
            raise BootstrapError("source_not_admitted")
        if integer(value) < source_revisions.get(source, 0):
            raise BootstrapError("non_monotonic_source_revision")
        source_revisions[source] = value
    base_revisions = current.source_revisions if current else {}
    gaps = (coverage_gaps(release["coverage_gaps"], admissions) if "coverage_gaps" in release
            else current.gaps if current else None)
    rejected = []
    candidates = defaultdict(list)
    for line, raw in enumerate(release["records"], 1):
        try:
            if not isinstance(raw, dict):
                raise BootstrapError("invalid_record")
            record = raw.get("record")
            if raw.get("level") == "A":
                # Навіть якщо оператор помилково подав локальний факт, ніколи не переносити його.
                raise BootstrapError("private_level")
            if isinstance(record, dict) and record.get("type") == "pereplata_snapshot":
                if raw.get("source") != "pereplata" or raw.get("level") != "C" or "pereplata" not in admissions:
                    raise BootstrapError("source_not_admitted")
                expanded = _d3_rows(raw, record)
            else:
                if raw.get("evidence") == "date_from_d3":
                    raise BootstrapError("requires_d3_snapshot")
                expanded = ((raw, None),)
            for item, error in expanded:
                if error:
                    rejected.append(Rejection(line, error))
                    continue
                try:
                    entry = parse_record(item, admissions)
                    check_released(entry, released_on)
                    if entry.category is not None and entry.category not in dictionary["categories"]:
                        raise BootstrapError("unknown_category")
                    if entry.source_revision is not None and entry.source_revision > source_revisions.get(entry.source, 0):
                        raise BootstrapError("unknown_source_revision")
                    candidates[entry.key].append((line, entry))
                except ValueError as exc:
                    rejected.append(Rejection(line, str(exc) if isinstance(exc, BootstrapError) else "invalid_domain_record"))
        except ValueError as exc:
            rejected.append(Rejection(line, str(exc) if isinstance(exc, BootstrapError) else "invalid_domain_record"))
    if withdrawals := release.get("withdraw_releases", []):
        _withdrawals(withdrawals, source_revisions, current, previous, candidates, admissions,
                     withdrawal_snapshots, schema_version, key)
    elif not isinstance(withdrawals, list):
        raise BootstrapError("invalid_withdrawals")
    rows = previous.copy()
    for key, choices in candidates.items():
        old = previous.get(key)
        applicable = []
        for line, entry in choices:
            if entry.source_revision is not None and entry.source_revision <= base_revisions.get(entry.source, 0):
                if old is not None and _rank(entry) == _rank(old) and _fact(entry) != _fact(old):
                    rejected.append(Rejection(line, "equal_rank_conflict"))
                continue  # Старий випуск не створює нових ключів або не змінює чинний стан.
            applicable.append((line, entry))
        if applicable and (selected := _winner(applicable, old, rejected)) is not None:
            rows[key] = selected
    for key, entry in list(rows.items()):
        if entry.record["type"] == "price":
            card = rows.get(("product", entry.record["product_key"]))
            if card is None or card.source != entry.source:
                if key in previous:
                    raise BootstrapError("invalid_base_card_dependency")
                for line, _ in candidates[key]:
                    rejected.append(Rejection(line, "missing_public_card"))
                del rows[key]
            elif entry.category != card.category:
                rows[key] = replace(entry, category=card.category)
        elif entry.category is not None and entry.category not in dictionary["categories"]:
            raise BootstrapError("missing_existing_category")
    # Дельта містить залежності карток, але не старі факти з непорушених частин.
    delta_keys = {key for key, entry in rows.items() if entry != previous.get(key)}
    if current:
        required_cards = {(rows[key].source, rows[key].partition[3]) for key in delta_keys if rows[key].record["type"] == "price"}
        delta_keys.update(key for key, row in rows.items() if row.record["type"] == "product" and
                          (row.source, row.record["chain"]) in required_cards)
    staging = Path(mkdtemp(prefix=".bootstrap-", dir=output.parent))
    try:
        snapshot = _write_package(staging / "snapshot", kind="snapshot", release=release, base=None, head_sha=None,
                                  admissions=admissions, source_revisions=source_revisions, rows=rows.values(),
                                  dictionary=dictionary, gaps=gaps, signing_key=signing_key)
        delta = (_write_package(staging / "delta", kind="delta", release=release, base=current, head_sha=snapshot.sha256,
                                admissions=admissions, source_revisions=source_revisions,
                                rows=(rows[key] for key in delta_keys), dictionary=dictionary, gaps=gaps,
                                signing_key=signing_key)
                 if current else None)
        staging.rename(output)
    finally:
        if staging.exists():
            rmtree(staging)
    return BuildResult(snapshot, delta, tuple(sorted(set(rejected), key=lambda item: (item.line, item.reason))))
