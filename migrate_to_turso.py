"""
migrate_to_turso.py
===================
Copia todas las filas de data/apuestas.db (SQLite local) a Turso sin duplicar.

Uso:
    TURSO_DATABASE_URL=... TURSO_AUTH_TOKEN=... \
        .venv/bin/python migrate_to_turso.py

Requiere que la base Turso exista. El esquema se crea automaticamente.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import config
import db_backend
from database import SignalDB


def _columns(conn) -> list[str]:
    rows = conn.execute("PRAGMA table_info(apuestas)").fetchall()
    return [str(row["name"]) for row in rows]


def migrate(source: Path, dry_run: bool = False) -> int:
    if not db_backend.turso_configured():
        print(
            "ERROR: faltan TURSO_DATABASE_URL y TURSO_AUTH_TOKEN en el entorno.",
            file=sys.stderr,
        )
        return 2
    if not source.exists():
        print(f"ERROR: no existe la base local {source}", file=sys.stderr)
        return 2

    local = SignalDB(source, use_turso=False)
    remote = SignalDB(use_turso=True)
    try:
        columns = _columns(local.conn)
        if not columns:
            print("ERROR: la base local no tiene tabla apuestas.", file=sys.stderr)
            return 2
        rows = local.list_signals()
        before = remote.conn.execute("SELECT COUNT(*) AS n FROM apuestas").fetchone()["n"]
        placeholders = ", ".join("?" for _ in columns)
        column_sql = ", ".join(columns)
        sql = (
            f"INSERT OR IGNORE INTO apuestas ({column_sql}) "
            f"VALUES ({placeholders})"
        )
        inserted = 0
        for row in rows:
            values = tuple(row.get(column) for column in columns)
            if dry_run:
                continue
            cur = remote.conn.execute(sql, values)
            inserted += int(cur.rowcount or 0)
        if not dry_run:
            remote.conn.commit()
        after = remote.conn.execute("SELECT COUNT(*) AS n FROM apuestas").fetchone()["n"]
        print(f"Origen : {source} ({len(rows)} filas)")
        print(f"Destino: {remote.path}")
        print(f"Backend: {remote.backend}")
        print(f"Filas antes: {before} | insertadas: {after - before} | despues: {after}")
        if dry_run:
            print("DRY-RUN: no se escribio nada en Turso.")
        return 0
    finally:
        remote.close()
        local.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Migra apuestas.db local a Turso")
    parser.add_argument(
        "--source",
        type=Path,
        default=config.DB_PATH,
        help="Ruta del SQLite local (por defecto data/apuestas.db)",
    )
    parser.add_argument("--dry-run", action="store_true", help="No escribe en Turso")
    args = parser.parse_args()
    return migrate(args.source, dry_run=args.dry_run)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
