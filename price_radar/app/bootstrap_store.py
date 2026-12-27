"""Сховище незмінних частин. Автоматичної мережевої адреси до H.4 немає."""

from collections.abc import Mapping
from datetime import date
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import MappingProxyType

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .bootstrap import MAX_MANIFEST, MANIFEST_FILE, Admission, BootstrapError, Manifest, Part, read_manifest

SIGNATURE_FILE = MANIFEST_FILE + '.sig'


def read_manifest_bytes(path: Path) -> bytes:
    with path.open('rb') as stream:
        data = stream.read(MAX_MANIFEST + 1)
    if len(data) > MAX_MANIFEST:
        raise BootstrapError('manifest_limit')
    return data


def check_signature(data: bytes, path: Path, key: Ed25519PublicKey) -> None:
    try:
        with path.open('rb') as stream:
            signature = stream.read(65)
        key.verify(signature, data)
    except (InvalidSignature, FileNotFoundError):
        raise BootstrapError('invalid_signature') from None


class LocalBootstrapStore:
    """Оператор довіряє локальному вказівнику snapshot, а не URL з маніфесту.

    staging — каталог даних add-on'а поза PostgreSQL та її резервними копіями.
    У ньому лежить монотонна межа перевіреного випуску. snapshot обов'язковий;
    delta — необов'язковий супутній пакет тієї самої ревізії для оптимізації.
    """

    def __init__(self, root: Path, *, key: Ed25519PublicKey, admissions: Mapping[str, Admission], staging: Path):
        self.root = root.resolve()
        self.staging = staging.resolve()
        if self.staging == self.root or self.staging.is_relative_to(self.root):
            raise ValueError('bootstrap_staging_inside_repository')
        self._key = key
        self._admissions = MappingProxyType(dict(admissions))
        self._watermark = self.staging / 'bootstrap-head.json'

    def _file(self, kind: str, name: str) -> Path:
        file = (self.root / kind / name).resolve()
        if not file.is_relative_to(self.root):
            raise BootstrapError('invalid_repository_path')
        if not file.is_file():
            raise FileNotFoundError(name)
        return file

    def manifest(self, kind: str, *, max_schema_version: int, today: date) -> Manifest | None:
        try:
            data = read_manifest_bytes(self._file(kind, MANIFEST_FILE))
        except FileNotFoundError:
            if not (self.root / kind / MANIFEST_FILE).exists():
                return None
            raise
        try:
            signature = self._file(kind, SIGNATURE_FILE)
        except FileNotFoundError:
            raise BootstrapError('invalid_signature') from None
        check_signature(data, signature, self._key)
        manifest = read_manifest(data, admissions=self._admissions, max_schema_version=max_schema_version)
        if manifest.kind != kind or date.fromisoformat(manifest.released_on) > today:
            raise BootstrapError('invalid_release_date_or_kind')
        return manifest

    def part(self, manifest: Manifest, part: Part) -> Path:
        return self._file(manifest.kind, part.name)

    def attest(self, manifest: Manifest, *, persist: bool = True) -> None:
        """Перевірити верхню межу; перед активацією зафіксувати її навіть до читання частин."""
        try:
            with self._watermark.open('rb') as stream:
                previous = json.loads(stream.read(MAX_MANIFEST))
        except FileNotFoundError:
            previous = None
        except (ValueError, UnicodeError):
            raise BootstrapError('invalid_local_watermark') from None
        current = [manifest.revision, manifest.sha256, dict(manifest.source_revisions)]
        if previous is not None:
            if (not isinstance(previous, list) or len(previous) != 3 or type(previous[0]) is not int
                    or not isinstance(previous[1], str) or not isinstance(previous[2], dict)
                    or any(type(revision) is not int for revision in previous[2].values())):
                raise BootstrapError('invalid_local_watermark')
            if (manifest.revision < previous[0] or (manifest.revision == previous[0] and manifest.sha256 != previous[1])
                    or any(manifest.source_revisions.get(source, 0) < revision for source, revision in previous[2].items())):
                raise BootstrapError('release_replay')
            if previous == current:
                return
        if not persist:
            return
        self.staging.mkdir(parents=True, exist_ok=True)
        name = None
        try:
            with NamedTemporaryFile(dir=self.staging, delete=False) as stream:
                name = Path(stream.name)
                stream.write(json.dumps(current, separators=(',', ':')).encode())
                stream.flush()
                os.fsync(stream.fileno())
            name.replace(self._watermark)
            if os.name == 'posix':
                directory = os.open(self.staging, os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if name is not None:
                name.unlink(missing_ok=True)
