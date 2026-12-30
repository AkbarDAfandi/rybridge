"""Persistent byte-string key/value databases for the gRPC DB RPCs.

The Windows bridge stores arbitrary byte keys and values per ``dbpath`` (which
may be any string, including an empty string, a config name such as
``CONFIG`` or an absolute path).  We keep one JSON file per dbpath under
``<data_dir>/db`` and preserve byte-exact keys/values via base64.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
from pathlib import Path

MISSING_ERROR = "can not find item"


def _b64e(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _b64d(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"))


class KVDatabase:
    def __init__(self, data_dir: str | os.PathLike[str]):
        self.data_dir = Path(data_dir)
        self.db_dir = self.data_dir / "db"
        self.db_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._cache: dict[str, dict[bytes, bytes]] = {}

    def _file_for(self, dbpath: str) -> Path:
        digest = hashlib.sha256(dbpath.encode("utf-8", "surrogatepass")).hexdigest()
        return self.db_dir / f"{digest}.json"

    def _load(self, dbpath: str) -> dict[bytes, bytes]:
        if dbpath in self._cache:
            return self._cache[dbpath]
        path = self._file_for(dbpath)
        items: dict[bytes, bytes] = {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            for key_b64, value_b64 in raw.get("items", []):
                items[_b64d(key_b64)] = _b64d(value_b64)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            # A corrupt or unreadable DB is treated as empty rather than
            # preventing the bridge from starting.
            items = {}
        self._cache[dbpath] = items
        return items

    def _save(self, dbpath: str, items: dict[bytes, bytes]) -> None:
        path = self._file_for(dbpath)
        encoded = {
            "dbpath": dbpath,
            "items": [[_b64e(k), _b64e(v)] for k, v in sorted(items.items())],
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".db-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(encoded, fh, ensure_ascii=True)
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def insert(self, dbpath: str, key: bytes, value: bytes) -> str:
        key = bytes(key)
        value = bytes(value)
        with self._lock:
            items = self._load(str(dbpath))
            items[key] = value
            try:
                self._save(str(dbpath), items)
            except OSError as exc:
                return str(exc)
        return ""

    def delete(self, dbpath: str, key: bytes) -> str:
        key = bytes(key)
        with self._lock:
            items = self._load(str(dbpath))
            if key in items:
                del items[key]
                try:
                    self._save(str(dbpath), items)
                except OSError as exc:
                    return str(exc)
        return ""

    def get(self, dbpath: str, key: bytes) -> tuple[bytes, str]:
        key = bytes(key)
        with self._lock:
            items = self._load(str(dbpath))
            if key not in items:
                return b"", MISSING_ERROR
            return items[key], ""

    def all_keys(self, dbpath: str) -> tuple[list[bytes], str]:
        with self._lock:
            items = self._load(str(dbpath))
            return sorted(items.keys()), ""

    def all_values(self, dbpath: str) -> tuple[list[bytes], str]:
        with self._lock:
            items = self._load(str(dbpath))
            return [items[key] for key in sorted(items.keys())], ""
