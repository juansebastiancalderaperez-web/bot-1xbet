"""Test de compatibilidad de filas para Turso (sin red).

Reproduce el caso que falló: turso_serverless devolvía tuplas y database.py
accedía a ``row["name"]``. El wrapper debe entregar RowDict con nombre e índice.

Ejecutar:  .venv/bin/python test_turso_rows.py
"""

from db_backend import _ConnectionWrapper


class _FakeCursor:
    description = [("name", "TEXT"), ("value", "INT")]
    rowcount = 1
    lastrowid = 7

    def execute(self, *_args):
        return self

    def executemany(self, *_args):
        return self

    def executescript(self, *_args):
        return self

    def fetchone(self):
        return ("grupo_correlacion", 3)

    def fetchall(self):
        return [("a", 1), ("b", 2)]

    def fetchmany(self, *_args):
        return self.fetchall()

    def __iter__(self):
        return iter(self.fetchall())

    def close(self):
        pass


class _FakeConnection:
    in_transaction = False

    def cursor(self):
        return _FakeCursor()

    def execute(self, *_args):
        return _FakeCursor()

    def executemany(self, *_args):
        return _FakeCursor()

    def executescript(self, *_args):
        return _FakeCursor()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def _run() -> None:
    conn = _ConnectionWrapper(_FakeConnection())
    row = conn.execute("PRAGMA table_info(apuestas)").fetchone()
    assert row["name"] == "grupo_correlacion", row
    assert row[0] == "grupo_correlacion", row
    assert dict(row)["value"] == 3, row

    rows = conn.execute("SELECT name, value FROM apuestas").fetchall()
    assert [item["name"] for item in rows] == ["a", "b"], rows
    assert [item[1] for item in rows] == [1, 2], rows

    print("test_turso_rows: OK")
    print("  Turso tuples -> acceso row['col'], row[0] y dict(row)")


if __name__ == "__main__":  # pragma: no cover
    _run()
