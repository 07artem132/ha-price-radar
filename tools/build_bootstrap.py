"""Офлайн-підготовка локального кандидата D11: python -m tools.build_bootstrap --help."""

import argparse
from pathlib import Path
import sys

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from price_radar.app.bootstrap import BootstrapError, canonical_json, read_admissions
from price_radar.app.bootstrap_build import build_release


def _withdrawal_snapshot(value: str) -> tuple[tuple[str, int], Path]:
    identifier, equals, directory = value.partition("=")
    source, colon, revision = identifier.partition(":")
    try:
        number = int(revision)
    except ValueError:
        number = 0
    if not equals or not colon or not source or not directory or number <= 0:
        raise argparse.ArgumentTypeError("потрібно ДЖЕРЕЛО:РЕВІЗІЯ=КАТАЛОГ")
    return (source, number), Path(directory)


def _signing_key(path: Path) -> Ed25519PrivateKey:
    with path.open("rb") as stream:
        pem = stream.read(4097)
    try:
        if len(pem) > 4096 or not isinstance(key := load_pem_private_key(pem, password=None), Ed25519PrivateKey):
            raise ValueError
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise BootstrapError("invalid_signing_key") from None
    return key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Зібрати й підписати стартовий архів локально, без мережі й БД.")
    parser.add_argument("selection", type=Path, help="Окрема дозволена публічна вибірка price-radar-public-selection v1")
    parser.add_argument("output", type=Path, help="Новий каталог; знімок snapshot/ і, за наявності бази, дельта delta/")
    parser.add_argument("--admissions", type=Path, required=True, help="Окремий довірений файл підтверджених дозволів D10")
    parser.add_argument("--signing-key", type=Path, required=True, help="Локальний приватний ключ Ed25519 (PEM PKCS#8 без пароля)")
    parser.add_argument("--base-snapshot", type=Path, help="Каталог попереднього повного знімка для добової дельти")
    parser.add_argument("--withdrawal-snapshot", action="append", type=_withdrawal_snapshot, default=[],
                        metavar="ДЖЕРЕЛО:РЕВІЗІЯ=КАТАЛОГ", help="Довірений збережений знімок старішого випуску; можна повторювати")
    args = parser.parse_args(argv)
    try:
        archived = dict(args.withdrawal_snapshot)
        if len(archived) != len(args.withdrawal_snapshot):
            raise BootstrapError("duplicate_withdrawal_snapshot")
        result = build_release(args.selection.read_bytes(), args.output, admissions=read_admissions(args.admissions.read_bytes()),
                               base_directory=args.base_snapshot, withdrawal_snapshots=archived,
                               signing_key=_signing_key(args.signing_key))
    except BootstrapError as exc:
        print(canonical_json({"error": str(exc)}).decode(), file=sys.stderr)
        return 2
    except OSError:
        print('{"error":"local_io_error"}', file=sys.stderr)
        return 2
    summary = dict(revision=result.snapshot.revision, snapshot_sha256=result.snapshot.sha256,
                   delta_sha256=result.delta.sha256 if result.delta else None,
                   coverage=[dict(kind=part.kind, source=part.source, chain=part.chain, geography=part.geography,
                                  month=part.month, rows=part.rows) for part in result.snapshot.parts if part.month != "all"],
                   gaps="unknown" if result.snapshot.gaps is None else [item.wire for item in result.snapshot.gaps],
                   rejected=[dict(line=item.line, reason=item.reason) for item in result.rejected])
    print(canonical_json(summary).decode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
