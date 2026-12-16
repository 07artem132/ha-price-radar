"""Шифрування облікових даних ключем поза PostgreSQL."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.fernet import Fernet


class Vault:
    def __init__(self, key_path: Path) -> None:
        self._key_path = key_path

    def has_key(self) -> bool:
        return self._key_path.is_file()

    def _create_key(self) -> bytes:
        directory = self._key_path.parent
        directory.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        temporary = NamedTemporaryFile(dir=directory, prefix=".accounts-key-", delete=False)
        try:
            with temporary:
                temporary.write(key)
                temporary.flush()
                os.fsync(temporary.fileno())
            # Публікуємо готовий ключ атомарно, не замінюючи ключ іншого процесу.
            try:
                os.link(temporary.name, self._key_path)
            except FileExistsError:
                return self._key_path.read_bytes()
            return key
        finally:
            os.unlink(temporary.name)

    def encrypt(self, obj: dict) -> bytes:
        try:
            key = self._key_path.read_bytes()
        except FileNotFoundError:
            key = self._create_key()
        return Fernet(key).encrypt(json.dumps(obj).encode())

    def decrypt(self, data: bytes) -> dict:
        return json.loads(Fernet(self._key_path.read_bytes()).decrypt(data))
