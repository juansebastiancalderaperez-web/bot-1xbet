"""
database.py
===========
Persistencia en SQLite (data/apuestas.db).

Responsabilidades:
- Guardar cada senal enviada (PENDIENTE por defecto).
- Evitar alertas duplicadas del mismo partido + mercado (indice UNIQUE).
- Liquidar apuestas (GANADA / PERDIDA / NULA) calculando la ganancia neta.
- Agregar metricas: banca actual, yield, ROI, acierto, curva de banca.

Todas las fechas se guardan en hora local de Argentina (America/Argentina/
Buenos_Aires, UTC-3): ``fecha`` = "YYYY-MM-DD HH:MM:SS" e ``inicio`` =
"YYYY-MM-DD HH:MM ART" (convertido desde el startTime UTC de OddsPapi).

Cada senal guarda su ``grupo_correlacion`` ("resultado", "corners", "tarjetas").
La regla de negocio del escaneo es UNA sola apuesta total por encuentro: antes
de guardar se consulta ``exists_match()``, que cruza alias de equipos y una
ventana de ±30 minutos. Los grupos siguen usándose para clasificar y para
compatibilidad con el historial.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import config
import db_backend
import timeutil
from team_names import same_event, same_match


SCHEMA = """
CREATE TABLE IF NOT EXISTS apuestas (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha           TEXT    NOT NULL,
    deporte         TEXT    NOT NULL,
    liga            TEXT    DEFAULT '',
    partido         TEXT    NOT NULL,
    mercado         TEXT    NOT NULL,
    cuota_pinnacle  REAL    NOT NULL,
    cuota_1xbet     REAL    NOT NULL,
    ev_porcentaje   REAL    NOT NULL,
    stake_usd       REAL    NOT NULL,
    estado          TEXT    NOT NULL DEFAULT 'PENDIENTE',
    ganancia_neta   REAL    NOT NULL DEFAULT 0.0,
    probabilidad    REAL    DEFAULT 0.0,
    cuota_justa     REAL    DEFAULT 0.0,
    kelly           REAL    DEFAULT 0.0,
    inicio          TEXT    DEFAULT '',
    alerta_ia       TEXT    DEFAULT '',
    notificado      INTEGER DEFAULT 0,
    -- Grupo de correlacion del mercado (ver main.CORRELATION_GROUPS).
    grupo_correlacion TEXT  DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_apuestas_partido_mercado
    ON apuestas (partido, mercado);

CREATE INDEX IF NOT EXISTS idx_apuestas_estado ON apuestas (estado);
CREATE INDEX IF NOT EXISTS idx_apuestas_fecha  ON apuestas (fecha);
-- El indice (partido, grupo_correlacion) se crea en _migrate(): tiene que ir
-- DESPUES del ALTER TABLE en las bases antiguas que aun no tienen la columna.
"""


def _now() -> str:
    """Momento actual en la zona del bot (Argentina, UTC-3), no la del sistema."""
    return timeutil.local_stamp()


def calcular_ganancia(estado: str, stake: float, cuota_1xbet: float) -> float:
    """Ganancia neta de una apuesta segun su resultado.

    GANADA -> stake * (cuota - 1)
    PERDIDA -> -stake
    NULA   -> 0.0  (stake devuelto)
    """
    estado = (estado or "").upper()
    if estado == "GANADA":
        return round(float(stake) * (float(cuota_1xbet) - 1.0), 2)
    if estado == "PERDIDA":
        return round(-float(stake), 2)
    return 0.0


class SignalDB:
    """Acceso a la base de datos de senales."""

    def __init__(
        self,
        path: Optional[str | Path] = None,
        *,
        use_turso: Optional[bool] = None,
    ) -> None:
        target = Path(path) if path is not None else config.DB_PATH
        self.conn, self.backend = db_backend.connect(target, use_turso=use_turso)
        self.path = (
            config.TURSO_DATABASE_URL if self.backend == "turso" else str(target)
        )
        self._lock = threading.Lock()
        with self._lock:
            self.conn.executescript(SCHEMA)
            self._migrate()
            self.conn.commit()

    def _migrate(self) -> None:
        """Pone al dia bases creadas con versiones anteriores (idempotente).

        - Anade ``grupo_correlacion`` a ``apuestas`` si la tabla ya existia
          (``CREATE TABLE IF NOT EXISTS`` no toca tablas existentes).
        - Rellena el grupo de las senales antiguas a partir de la etiqueta de
          mercado guardada: antes de esta version solo habia una apuesta por
          partido, asi que sin el grupo no se podrian comparar.
        - Crea el indice ``(partido, grupo_correlacion)`` que usa
          ``exists_group()``. Va aqui y no en SCHEMA porque en una base vieja
          la columna todavia no existe al ejecutar el esquema.
        """
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(apuestas)")}
        if "grupo_correlacion" not in columns:
            self.conn.execute(
                "ALTER TABLE apuestas ADD COLUMN grupo_correlacion TEXT DEFAULT ''"
            )
            # "Córners Total 9.5 - Over" -> corners; LIKE 'C%rners%' evita
            # depender del encoding de la tilde.
            self.conn.execute(
                "UPDATE apuestas SET grupo_correlacion = CASE "
                " WHEN mercado LIKE 'C%rners%' THEN 'corners' "
                " WHEN mercado LIKE 'Tarjetas%' THEN 'tarjetas' "
                " ELSE 'resultado' END "
                "WHERE COALESCE(grupo_correlacion, '') = ''"
            )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_apuestas_partido_grupo "
            "ON apuestas (partido, grupo_correlacion)"
        )

    # -- ciclo de vida ------------------------------------------------------
    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def __enter__(self) -> "SignalDB":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # -- escritura ----------------------------------------------------------
    def add_signal(self, data: Dict[str, Any]) -> Optional[int]:
        """Inserta una senal. Devuelve el id o None si ya existia (duplicada).

        La clave de deduplicacion es (partido, mercado).
        """
        required = ("partido", "mercado", "cuota_pinnacle", "cuota_1xbet", "ev_porcentaje", "stake_usd")
        missing = [k for k in required if data.get(k) in (None, "")]
        if missing:
            raise ValueError(f"faltan campos obligatorios: {', '.join(missing)}")

        sql = """
        INSERT OR IGNORE INTO apuestas
            (fecha, deporte, liga, partido, mercado, cuota_pinnacle, cuota_1xbet,
             ev_porcentaje, stake_usd, estado, ganancia_neta, probabilidad,
             cuota_justa, kelly, inicio, alerta_ia, notificado, grupo_correlacion)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        params = (
            data.get("fecha") or _now(),
            data.get("deporte", ""),
            data.get("liga", ""),
            data["partido"],
            data["mercado"],
            float(data["cuota_pinnacle"]),
            float(data["cuota_1xbet"]),
            float(data["ev_porcentaje"]),
            float(data["stake_usd"]),
            (data.get("estado") or config.STATE_DEFAULT).upper(),
            0.0,
            float(data.get("probabilidad") or 0.0),
            float(data.get("cuota_justa") or 0.0),
            float(data.get("kelly") or 0.0),
            # startTime UTC de OddsPapi -> "YYYY-MM-DD HH:MM ART" legible.
            timeutil.format_kickoff(data.get("inicio", "")),
            (data.get("alerta_ia") or "")[:1200],
            1 if data.get("notificado") else 0,
            # "resultado" / "corners" / "tarjetas" (ver main.correlation_group).
            str(data.get("grupo_correlacion") or "").strip(),
        )
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return int(cur.lastrowid) if cur.rowcount else None

    def set_estado(self, signal_id: int, estado: str) -> Optional[Dict[str, Any]]:
        """Liquida una apuesta y recalcula su ganancia neta."""
        return self.settle_signal(signal_id, estado)

    def settle_signal(
        self,
        signal_id: int,
        estado: str,
        ganancia_neta: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Liquida con una ganancia explicita (para lineas .25/.75).

        ``set_estado()`` calcula la ganancia completa de GANADA/PERDIDA/NULA.
        El auto-liquidador necesita importes parciales (media apuesta ganada y
        media devuelta, por ejemplo), por eso permite pasar ``ganancia_neta``.
        """
        estado = (estado or "").upper()
        if estado not in config.VALID_STATES:
            raise ValueError(f"estado no valido: {estado}")

        with self._lock:
            row = self.conn.execute("SELECT * FROM apuestas WHERE id = ?", (signal_id,)).fetchone()
            if row is None:
                return None
            if ganancia_neta is None:
                ganancia = calcular_ganancia(estado, row["stake_usd"], row["cuota_1xbet"])
            else:
                ganancia = round(float(ganancia_neta), 2)
            self.conn.execute(
                "UPDATE apuestas SET estado = ?, ganancia_neta = ? WHERE id = ?",
                (estado, ganancia, signal_id),
            )
            self.conn.commit()
            updated = dict(self.conn.execute("SELECT * FROM apuestas WHERE id = ?", (signal_id,)).fetchone())
        return updated

    def mark_notificado(self, signal_id: int, notificado: bool = True) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE apuestas SET notificado = ? WHERE id = ?",
                (1 if notificado else 0, signal_id),
            )
            self.conn.commit()

    def delete_signal(self, signal_id: int) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM apuestas WHERE id = ?", (signal_id,))
            self.conn.commit()
            return bool(cur.rowcount)

    # -- lectura ------------------------------------------------------------
    def exists(self, partido: str, mercado: str, inicio: str = "") -> bool:
        """True si ya se envio una alerta para ese partido + mercado.

        Con ``inicio`` compara tambien alias de equipos de distintas fuentes y
        una ventana de ±30 minutos. Sin ``inicio`` mantiene la comparacion
        exacta historica.
        """
        if not inicio:
            row = self.conn.execute(
                "SELECT 1 FROM apuestas WHERE partido = ? AND mercado = ? LIMIT 1",
                (partido, mercado),
            ).fetchone()
            return row is not None
        rows = self.conn.execute(
            "SELECT partido, inicio FROM apuestas WHERE mercado = ?",
            (mercado,),
        ).fetchall()
        return any(
            same_event(partido, row["partido"], inicio, row["inicio"])
            for row in rows
        )

    def exists_group(
        self, partido: str, grupo_correlacion: str, inicio: str = ""
    ) -> bool:
        """True si ya hay una apuesta de ese grupo de correlacion en el partido.

        Sirve para no solapar apuestas dependientes entre escaneos: si ya se
        alerto el mejor +EV de "resultado", "corners" o "tarjetas" en ese
        partido, no se repite el grupo (aunque sea otra linea u otro lado).
        Con ``inicio`` cruza alias entre OddsPapi/API-Football y exige que los
        inicios esten dentro de ±30 minutos. Grupos distintos si se permiten.
        """
        grupo = str(grupo_correlacion or "").strip()
        if not grupo:
            return False
        if not inicio:
            row = self.conn.execute(
                "SELECT 1 FROM apuestas WHERE partido = ? AND grupo_correlacion = ? LIMIT 1",
                (partido, grupo),
            ).fetchone()
            return row is not None
        rows = self.conn.execute(
            "SELECT partido, inicio FROM apuestas WHERE grupo_correlacion = ?",
            (grupo,),
        ).fetchall()
        return any(
            same_event(partido, row["partido"], inicio, row["inicio"])
            for row in rows
        )

    def exists_match(self, partido: str, inicio: str = "") -> bool:
        """True si ya hay una apuesta para ese encuentro (una sola por partido).

        Considera senales PENDIENTES de cualquier fecha y cualquier senal
        creada hoy, independientemente del mercado o del grupo. El matching
        normaliza alias de equipos y exige inicios dentro de ±30 minutos.
        """
        rows = self.conn.execute(
            "SELECT partido, inicio FROM apuestas "
            "WHERE UPPER(estado) = 'PENDIENTE' OR date(fecha) = ?",
            (timeutil.day_key(),),
        ).fetchall()
        return any(
            same_match(partido, row["partido"], inicio, row["inicio"])
            for row in rows
        )

    def list_signals(self, estado: Optional[str] = None) -> List[Dict[str, Any]]:
        if estado:
            rows = self.conn.execute(
                "SELECT * FROM apuestas WHERE UPPER(estado) = ? ORDER BY id DESC",
                (estado.upper(),),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM apuestas ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

    def get(self, signal_id: int) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM apuestas WHERE id = ?", (signal_id,)).fetchone()
        return dict(row) if row else None

    # -- metricas -----------------------------------------------------------
    def get_metrics(
        self, bankroll_inicial: Optional[float] = None
    ) -> Dict[str, float]:
        """Alias de ``stats()`` para consumidores de notificaciones/dashboard."""
        return self.stats(bankroll_inicial)

    def stats(self, bankroll_inicial: Optional[float] = None) -> Dict[str, float]:
        """Metricas globales del historial."""
        bankroll_inicial = float(bankroll_inicial if bankroll_inicial is not None else config.BANKROLL_INICIAL)
        rows = self.list_signals()

        resueltas = [r for r in rows if str(r["estado"]).upper() in ("GANADA", "PERDIDA", "NULA")]
        pendientes = [r for r in rows if str(r["estado"]).upper() == "PENDIENTE"]
        ganadas = [r for r in resueltas if str(r["estado"]).upper() == "GANADA"]
        perdidas = [r for r in resueltas if str(r["estado"]).upper() == "PERDIDA"]
        nulas = [r for r in resueltas if str(r["estado"]).upper() == "NULA"]

        # El turnover solo cuenta dinero realmente arriesgado (las nulas se devuelven).
        turnover = sum(float(r["stake_usd"]) for r in resueltas if str(r["estado"]).upper() != "NULA")
        neto = round(sum(float(r["ganancia_neta"]) for r in resueltas), 2)
        banca_actual = round(bankroll_inicial + neto, 2)
        decididas = len(ganadas) + len(perdidas)

        return {
            "bankroll_inicial": round(bankroll_inicial, 2),
            "banca_actual": banca_actual,
            "neto": neto,
            "total_senales": float(len(rows)),
            "resueltas": float(len(resueltas)),
            "pendientes": float(len(pendientes)),
            "ganadas": float(len(ganadas)),
            "perdidas": float(len(perdidas)),
            "nulas": float(len(nulas)),
            "turnover": round(turnover, 2),
            "yield": round(neto / turnover * 100.0, 2) if turnover > 0 else 0.0,
            "roi": round(neto / bankroll_inicial * 100.0, 2) if bankroll_inicial > 0 else 0.0,
            "acierto": round(len(ganadas) / decididas * 100.0, 2) if decididas else 0.0,
            "stake_pendiente": round(sum(float(r["stake_usd"]) for r in pendientes), 2),
            "stake_medio": round(turnover / len(resueltas), 2) if resueltas else 0.0,
            "ev_medio": round(
                sum(float(r["ev_porcentaje"]) for r in rows) / len(rows), 2
            ) if rows else 0.0,
        }

    def equity_curve(self, bankroll_inicial: Optional[float] = None) -> List[Dict[str, Any]]:
        """Evolucion de la banca punto a punto (solo apuestas resueltas)."""
        bankroll_inicial = float(bankroll_inicial if bankroll_inicial is not None else config.BANKROLL_INICIAL)
        rows = self.conn.execute(
            "SELECT id, fecha, ganancia_neta, stake_usd FROM apuestas "
            "WHERE UPPER(estado) IN ('GANADA','PERDIDA','NULA') ORDER BY id ASC"
        ).fetchall()

        curva: List[Dict[str, Any]] = [{"n": 0, "fecha": "inicio", "banca": bankroll_inicial, "ganancia": 0.0}]
        banca = bankroll_inicial
        for i, row in enumerate(rows, start=1):
            banca += float(row["ganancia_neta"])
            curva.append(
                {
                    "n": i,
                    "fecha": row["fecha"],
                    "banca": round(banca, 2),
                    "ganancia": round(float(row["ganancia_neta"]), 2),
                }
            )
        return curva

    def by_sport(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT deporte, COUNT(*) AS n, ROUND(SUM(ganancia_neta), 2) AS neto, "
            "ROUND(SUM(stake_usd), 2) AS turnover "
            "FROM apuestas GROUP BY deporte ORDER BY n DESC"
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Autotest:  python3 database.py  (usa una base temporal)
# ---------------------------------------------------------------------------
def _selftest() -> None:
    import os
    import tempfile

    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.unlink(tmp)
    try:
        with SignalDB(tmp) as db:
            base = {
                "deporte": "Fútbol",
                "liga": "Premier League",
                "partido": "Arsenal vs Chelsea",
                "mercado": "Ganador del partido - Local",
                "grupo_correlacion": "resultado",
                "cuota_pinnacle": 2.00,
                "cuota_1xbet": 2.25,
                "ev_porcentaje": 9.88,
                "stake_usd": 10,
                "probabilidad": 0.4884,
                "cuota_justa": 2.0476,
                "kelly": 0.0791,
                "inicio": "2025-01-01T20:00:00Z",
                "alerta_ia": "Ventaja matematica clara.",
                "notificado": True,
            }
            first = db.add_signal(base)
            assert first is not None, "la primera insercion debe funcionar"
            duplicate = db.add_signal(base)
            assert duplicate is None, "el duplicado debe ignorarse"
            assert db.exists("Arsenal vs Chelsea", "Ganador del partido - Local")

            # Fechas en hora local: el ISO UTC se guarda legible ("... ART").
            stored = db.get(first)
            assert stored["inicio"] == timeutil.format_kickoff("2025-01-01T20:00:00Z")
            assert stored["inicio"].endswith(timeutil.LABEL), stored["inicio"]
            if timeutil.TZ_NAME == "America/Argentina/Buenos_Aires":
                assert stored["inicio"] == "2025-01-01 17:00 ART", stored["inicio"]
            assert len(stored["fecha"]) == 19 and stored["fecha"][10] == " ", stored["fecha"]

            db.add_signal({**base, "partido": "Lakers vs Celtics", "deporte": "Baloncesto",
                           "mercado": "Ganador del partido - Local", "cuota_1xbet": 1.95,
                           "cuota_pinnacle": 1.85, "ev_porcentaje": 5.0, "stake_usd": 8})

            db.set_estado(first, "GANADA")
            row = db.get(first)
            assert row["ganancia_neta"] == 12.50, row["ganancia_neta"]

            pendientes = db.list_signals("PENDIENTE")
            db.set_estado(pendientes[0]["id"], "PERDIDA")

            stats = db.stats(500)
            assert stats["neto"] == 4.50, stats
            assert stats["banca_actual"] == 504.50, stats
            assert stats["yield"] == 25.0, stats
            assert stats["roi"] == 0.90, stats
            assert len(db.equity_curve(500)) == 3

            # Grupos de correlacion: un grupo por partido, pero se pueden
            # combinar grupos distintos del mismo partido.
            assert stored["grupo_correlacion"] == "resultado", stored["grupo_correlacion"]
            assert db.exists_group("Arsenal vs Chelsea", "resultado")
            assert not db.exists_group("Arsenal vs Chelsea", "corners")
            corners_id = db.add_signal({
                **base,
                "mercado": "Córners Total 9.5 - Over",
                "grupo_correlacion": "corners",
            })
            assert corners_id is not None, "otro grupo del mismo partido si se permite"
            assert db.exists_group("Arsenal vs Chelsea", "corners")
            assert not db.exists_group("Arsenal vs Chelsea", "tarjetas")
            assert not db.exists_group("Otro vs Partido", "corners")
            assert not db.exists_group("Arsenal vs Chelsea", "")

            print("database: todos los tests OK")
            print(f"  {stats}")

        # Migracion: base antigua (sin grupo_correlacion) -> ALTER + backfill.
        legacy = tmp + ".legacy"
        conn = sqlite3.connect(legacy)
        conn.executescript(
            "CREATE TABLE apuestas ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " fecha TEXT NOT NULL, deporte TEXT NOT NULL, liga TEXT DEFAULT '',"
            " partido TEXT NOT NULL, mercado TEXT NOT NULL,"
            " cuota_pinnacle REAL NOT NULL, cuota_1xbet REAL NOT NULL,"
            " ev_porcentaje REAL NOT NULL, stake_usd REAL NOT NULL,"
            " estado TEXT NOT NULL DEFAULT 'PENDIENTE',"
            " ganancia_neta REAL NOT NULL DEFAULT 0.0,"
            " probabilidad REAL DEFAULT 0.0, cuota_justa REAL DEFAULT 0.0,"
            " kelly REAL DEFAULT 0.0, inicio TEXT DEFAULT '',"
            " alerta_ia TEXT DEFAULT '', notificado INTEGER DEFAULT 0);"
        )
        conn.executemany(
            "INSERT INTO apuestas (fecha, deporte, partido, mercado, cuota_pinnacle,"
            " cuota_1xbet, ev_porcentaje, stake_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("2025-01-01 10:00:00", "Fútbol", "A vs B",
                 "Córners Total 9.5 - Over", 1.90, 2.05, 4.0, 10.0),
                ("2025-01-01 10:00:00", "Fútbol", "A vs B",
                 "Ganador del partido - Local", 2.00, 2.20, 5.0, 10.0),
                ("2025-01-01 10:00:00", "Fútbol", "A vs B",
                 "Tarjetas Total 4.5 - Over", 1.90, 2.05, 3.0, 10.0),
            ],
        )
        conn.commit()
        conn.close()

        with SignalDB(legacy) as old:
            grupos = {r["mercado"]: r["grupo_correlacion"] for r in old.list_signals()}
            assert grupos["Córners Total 9.5 - Over"] == "corners", grupos
            assert grupos["Ganador del partido - Local"] == "resultado", grupos
            assert grupos["Tarjetas Total 4.5 - Over"] == "tarjetas", grupos
            for grupo in ("resultado", "corners", "tarjetas"):
                assert old.exists_group("A vs B", grupo), grupo
            assert not old.exists_group("A vs B", "otro")
        print("database: migracion de bases antiguas OK")
    finally:
        for suffix in ("", "-wal", "-shm", ".legacy", ".legacy-wal", ".legacy-shm"):
            try:
                os.unlink(tmp + suffix)
            except OSError:
                pass


if __name__ == "__main__":  # pragma: no cover
    _selftest()
