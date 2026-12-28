"""
db_backend.py
=============
Fabrica de conexiones de base de datos.

- Si ``TURSO_DATABASE_URL`` y ``TURSO_AUTH_TOKEN`` existen, usa el driver HTTP
  ``turso_serverless`` (DB-API compatible) contra Turso Cloud.
- Si no existen, usa SQLite local en ``data/apuestas.db`` para desarrollo.

``SignalDB(path=...)`` con una ruta explicita (tests, migracion) sigue usando
SQLite local aunque Turso este configurado, salvo que se pida ``use_turso=True``.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Tuple

import config

logger = logging.getLogger(__name__)


class RowDict(dict):
    """Fila compatible con sqlite3.Row: ``row["col"]``, ``row[0]`` y ``dict(row)``."""

    def __init__(self, keys: Iterable[str], values: Iterable[Any]) -> None:
        self._values = tuple(values)
        self._keys = tuple(str(key) for key in keys)
        super().__init__(zip(self._keys, self._values))

    def __getitem__(self, key: int | str | slice) -> Any:
        if isinstance(key, int):
            return self._values[key]
        if isinstance(key, slice):
            return self._values[key]
        return super().__getitem__(key)


def _row_from(raw: Any, description: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, RowDict):
        return raw
    if isinstance(raw, dict):
        return RowDict(raw.keys(), raw.values())
    if hasattr(raw, "keys") and hasattr(raw, "__getitem__"):
        try:
            keys = list(raw.keys())
            return RowDict(keys, [raw[key] for key in keys])
        except Exception:
            pass
    keys = [str(col[0]) for col in (description or ())]
    if keys and isinstance(raw, (tuple, list)) and len(keys) == len(raw):
        return RowDict(keys, raw)
    return raw


class _CursorWrapper:
    """Cursor que normaliza las filas de turso_serverless a RowDict."""

    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    def execute(self, sql: str, parameters: Sequence[Any] = ()) -> "_CursorWrapper":
        self._cursor.execute(sql, parameters)
        return self

    def executemany(
        self, sql: str, parameters: Iterable[Sequence[Any]]
    ) -> "_CursorWrapper":
        self._cursor.executemany(sql, parameters)
        return self

    def executescript(self, script: str) -> "_CursorWrapper":
        self._cursor.executescript(script)
        return self

    def fetchone(self) -> Any:
        return _row_from(self._cursor.fetchone(), self._cursor.description)

    def fetchall(self) -> list[Any]:
        return [_row_from(row, self._cursor.description) for row in self._cursor.fetchall()]

    def fetchmany(self, size: int | None = None) -> list[Any]:
        rows = (
            self._cursor.fetchmany(size)
            if size is not None
            else self._cursor.fetchmany()
        )
        return [_row_from(row, self._cursor.description) for row in rows]

    def __iter__(self):
        for row in self._cursor:
            yield _row_from(row, self._cursor.description)

    @property
    def description(self) -> Any:
        return self._cursor.description

    @property
    def rowcount(self) -> int:
        return int(self._cursor.rowcount)

    @property
    def lastrowid(self) -> Any:
        return self._cursor.lastrowid

    def close(self) -> None:
        self._cursor.close()


class _ConnectionWrapper:
    """Conexion de Turso con cursores que devuelven filas tipo sqlite3.Row."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def cursor(self) -> _CursorWrapper:
        return _CursorWrapper(self._conn.cursor())

    def execute(self, sql: str, parameters: Sequence[Any] = ()) -> _CursorWrapper:
        return _CursorWrapper(self._conn.execute(sql, parameters))

    def executemany(
        self, sql: str, parameters: Iterable[Sequence[Any]]
    ) -> _CursorWrapper:
        return _CursorWrapper(self._conn.executemany(sql, parameters))

    def executescript(self, script: str) -> _CursorWrapper:
        return _CursorWrapper(self._conn.executescript(script))

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    @property
    def in_transaction(self) -> bool:
        return bool(getattr(self._conn, "in_transaction", False))



def turso_configured() -> bool:
    return bool(config.TURSO_DATABASE_URL and config.TURSO_AUTH_TOKEN)


def _turso_url(url: str) -> str:
    # turso_serverless habla SQL-over-HTTP; acepta libsql:// en la CLI, pero
    # el endpoint HTTP es https://.
    url = url.strip()
    if url.startswith("libsql://"):
        return "https://" + url[len("libsql://") :]
    return url


def connect(
    path: Optional[str | Path] = None,
    *,
    use_turso: Optional[bool] = None,
) -> Tuple[Any, str]:
    """Devuelve ``(conn, backend)``; backend es "turso" o "sqlite"."""
    target = Path(path) if path is not None else config.DB_PATH
    if use_turso is None:
        use_turso = turso_configured() and target == config.DB_PATH

    if use_turso:
        if not turso_configured():
            raise RuntimeError(
                "Turso solicitado pero faltan TURSO_DATABASE_URL/TURSO_AUTH_TOKEN."
            )
        try:
            import turso_serverless
        except ImportError as exc:  # pragma: no cover - depende del entorno
            raise RuntimeError(
                "Falta turso_serverless. Instala requirements.txt para usar Turso."
            ) from exc
        conn = turso_serverless.connect(
            _turso_url(config.TURSO_DATABASE_URL),
            auth_token=config.TURSO_AUTH_TOKEN,
        )
        logger.info("Base de datos: Turso (%s)", _turso_url(config.TURSO_DATABASE_URL))
        return _ConnectionWrapper(conn), "turso"

    conn = sqlite3.connect(str(target), timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    logger.debug("Base de datos local: %s", target)
    return conn, "sqlite"
