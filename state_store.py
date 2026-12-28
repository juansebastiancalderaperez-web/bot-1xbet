"""
state_store.py
==============
Persistencia de los contadores JSON de presupuesto.

- Local: lee/escribe los archivos de siempre (data/*.json).
- Turso: guarda cada contador como JSON en la tabla ``bot_state``. Esto es
  imprescindible en GitHub Actions, donde el filesystem es efimero y los
  contadores deben sobrevivir entre ejecuciones.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict

import config
import timeutil
from db_backend import connect, turso_configured

logger = logging.getLogger(__name__)

STATE_TABLE = "bot_state"


def remote_for(path: str | Path) -> bool:
    """Solo los contadores por defecto van a Turso; los paths de test no."""
    if not turso_configured():
        return False
    return Path(path) in {config.API_USAGE_PATH, config.APIFOOTBALL_USAGE_PATH}


def _ensure_table(conn: Any) -> None:
    conn.executescript(
        f"CREATE TABLE IF NOT EXISTS {STATE_TABLE} ("
        " key TEXT PRIMARY KEY,"
        " value TEXT NOT NULL,"
        " updated_at TEXT NOT NULL"
        ");"
    )
    conn.commit()


def load_json(key: str, path: str | Path, default: Dict[str, Any]) -> Dict[str, Any]:
    if remote_for(path):
        try:
            conn, _ = connect(use_turso=True)
            try:
                _ensure_table(conn)
                row = conn.execute(
                    f"SELECT value FROM {STATE_TABLE} WHERE key = ?", (key,)
                ).fetchone()
                if row is None:
                    return dict(default)
                raw = json.loads(row["value"])
                return dict(raw) if isinstance(raw, dict) else dict(default)
            finally:
                conn.close()
        except Exception as exc:
            logger.warning(
                "No se pudo leer el contador %s desde Turso (%s); se usa local.",
                key,
                exc,
            )

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, dict) else dict(default)
    except (OSError, ValueError, json.JSONDecodeError):
        return dict(default)


def save_json(key: str, path: str | Path, data: Dict[str, Any]) -> None:
    if remote_for(path):
        try:
            conn, _ = connect(use_turso=True)
            try:
                _ensure_table(conn)
                payload = json.dumps(data, ensure_ascii=False)
                conn.execute(
                    f"INSERT OR REPLACE INTO {STATE_TABLE} (key, value, updated_at) "
                    "VALUES (?, ?, ?)",
                    (key, payload, timeutil.local_stamp()),
                )
                conn.commit()
            finally:
                conn.close()
            return
        except Exception as exc:
            logger.warning(
                "No se pudo guardar el contador %s en Turso (%s); se usa local.",
                key,
                exc,
            )

    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        logger.warning("No se pudo guardar %s: %s", path, exc)
