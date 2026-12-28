"""
timeutil.py
===========
Fechas y horas del bot en la zona horaria configurada (America/Argentina/Buenos_Aires, UTC-3).

OddsPapi entrega ``startTime`` siempre en **UTC** (p.ej. ``2026-11-14T00:00:00.000Z``).
Todo lo que se guarda en SQLite, se envia por ntfy o se muestra en el dashboard
pasa por aqui para quedar en hora local legible::

    2026-11-14T00:00:00.000Z  ->  "2026-11-13 21:00 ART"

Reglas:
- Cualquier valor con zona (``Z`` o ``+00:00``) se convierte a la TZ del bot.
- Un valor ya formateado ("2026-11-13 21:00 ART") se devuelve tal cual: las
  funciones son idempotentes, asi que se pueden aplicar varias veces.
- Las fechas ingenuas sin ``T`` ("2026-11-13 21:00") se dejan intactas: no se
  puede saber si son UTC o locales, y reinterpretarlas corromperia el historial.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import config

TZ = config.TIMEZONE
TZ_NAME = config.TIMEZONE_NAME
LABEL = config.TIMEZONE_LABEL

STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"   # para SQLite (fecha)
DISPLAY_FORMAT = "%Y-%m-%d %H:%M"    # para mostrar: "YYYY-MM-DD HH:MM ART"

# Python 3.11 acepta "Z"; se normaliza igualmente y se recortan fracciones
# de segundo con mas de 6 digitos (OddsPapi manda milisegundos).
_FRACTION_RE = re.compile(r"(\.\d{6})\d+")


def now_local() -> datetime:
    """Ahora en la zona del bot (datetime con tzinfo)."""
    return datetime.now(TZ)


def local_stamp(fmt: str = STAMP_FORMAT, moment: Optional[datetime] = None) -> str:
    """Marca de tiempo local, por defecto ``YYYY-MM-DD HH:MM:SS``."""
    return (moment or now_local()).astimezone(TZ).strftime(fmt)


def day_key(moment: Any = None) -> str:
    """Dia local ``YYYY-MM-DD`` (clave del reinicio diario del presupuesto)."""
    target = to_local(moment)
    return (target or now_local()).strftime("%Y-%m-%d")


def month_key(moment: Any = None) -> str:
    """Mes local ``YYYY-MM`` (clave del reinicio mensual del presupuesto)."""
    target = to_local(moment)
    return (target or now_local()).strftime("%Y-%m")


def parse_moment(value: Any) -> Optional[datetime]:
    """Convierte un texto ISO (UTC o con offset) en datetime con tzinfo.

    Devuelve None si el valor esta vacio, ya viene formateado ("... ART") o es
    una fecha ingenua sin hora: en esos casos no hay nada seguro que convertir.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)

    text = str(value).strip()
    if not text:
        return None

    candidate = text
    if candidate[-1:] in ("Z", "z"):
        candidate = candidate[:-1] + "+00:00"
    candidate = _FRACTION_RE.sub(r"\1", candidate)

    try:
        moment = datetime.fromisoformat(candidate)
    except ValueError:
        return None  # ya formateado, epoch numerico o formato desconocido

    if moment.tzinfo is None:
        # "2026-11-14T00:00:00" (ISO sin zona) se asume UTC; "2026-11-14 21:00"
        # es una fecha local ya formateada y se deja como esta.
        if "T" not in text:
            return None
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def to_local(value: Any) -> Optional[datetime]:
    """datetime en la TZ del bot, o None si no se puede interpretar."""
    moment = parse_moment(value)
    return moment.astimezone(TZ) if moment is not None else None


def _as_text(value: Any) -> str:
    """Texto limpio del valor; "" para None y NaN (filas vacias de pandas/SQLite)."""
    if value is None:
        return ""
    if isinstance(value, float) and value != value:  # NaN
        return ""
    return str(value).strip()


def format_kickoff(value: Any, empty: str = "") -> str:
    """``startTime`` UTC de OddsPapi -> ``YYYY-MM-DD HH:MM ART`` (idempotente)."""
    text = _as_text(value)
    if not text:
        return empty
    moment = to_local(text)
    if moment is None:
        return text
    return f"{moment.strftime(DISPLAY_FORMAT)} {LABEL}"


def format_stamp(value: Any, empty: str = "") -> str:
    """Igual que ``format_kickoff`` pero con segundos y sin etiqueta de zona."""
    text = _as_text(value)
    if not text:
        return empty
    moment = to_local(text)
    if moment is None:
        return text
    return moment.strftime(STAMP_FORMAT)


def offset_label() -> str:
    """Desplazamiento actual respecto a UTC, p.ej. ``UTC-3``."""
    offset: timedelta = now_local().utcoffset() or timedelta(0)
    total_minutes = int(offset.total_seconds()) // 60
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours}" + (f":{minutes:02d}" if minutes else "")


def caption() -> str:
    """Texto corto para cabeceras: ``Horarios en ART (UTC-3)``."""
    return f"Horarios en {LABEL} ({offset_label()})"


def log_time(*_args: Any) -> time.struct_time:
    """Converter para ``logging.Formatter``: logs en hora local, no del sistema."""
    return now_local().timetuple()


def _selftest() -> None:
    is_argentina = TZ_NAME == "America/Argentina/Buenos_Aires"
    midnight_utc = datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc) - TZ.utcoffset(datetime(2026, 11, 14, tzinfo=timezone.utc))
    expected = f"{midnight_utc.astimezone(TZ):%Y-%m-%d %H:%M} {LABEL}"

    # Todas las variantes de startTime de OddsPapi dan la misma hora local.
    for raw in (
        "2026-11-14T00:00:00.000Z",
        "2026-11-14T00:00:00Z",
        "2026-11-14T00:00:00.1234567Z",
        "2026-11-14T00:00:00+00:00",
    ):
        expected = "2026-11-13 20:00 VET" if config.TIMEZONE_NAME == "America/Caracas" else expected
        assert format_kickoff(raw) == expected, (raw, format_kickoff(raw), expected)
    if is_argentina:  # 00:00 UTC del 14 = 21:00 del 13 en Argentina (UTC-3)
        assert expected == "2026-11-13 21:00 ART", expected

    # Idempotente y tolerante a lo que ya esta en local, vacio o es NaN.
    assert format_kickoff(expected) == expected
    assert format_kickoff("2026-11-13 21:00") == "2026-11-13 21:00"
    assert format_kickoff("") == "" and format_kickoff(None) == ""
    assert format_kickoff(float("nan")) == ""   # filas vacias de pandas/SQLite
    assert format_kickoff("", empty="-") == "-"

    # Reinicio diario/mensual del presupuesto: manda el dia LOCAL.
    assert day_key(midnight_utc - timedelta(minutes=30)) == "2026-11-13"
    assert day_key(midnight_utc + timedelta(minutes=30)) == "2026-11-14"
    assert month_key(datetime(2026, 11, 15, 12, tzinfo=timezone.utc)) == "2026-11"
    if is_argentina:  # 02:00Z del 1/12 = 30/11 23:00 ART; 04:00Z = 01/12 01:00 ART
        assert month_key("2026-12-01T02:00:00Z") == "2026-11"
        assert month_key("2026-12-01T04:00:00Z") == "2026-12"

    assert format_stamp("2026-11-14T00:00:00Z") == f"{datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc).astimezone(TZ):%Y-%m-%d %H:%M:%S}"
    assert offset_label().startswith("UTC"), offset_label()
    if is_argentina:
        assert offset_label() == "UTC-3", offset_label()
    assert LABEL in caption()
    print("timeutil: todos los tests OK")
    print(f"  {caption()} | ejemplo: {format_kickoff('2026-11-14T00:00:00.000Z')}")


if __name__ == "__main__":  # pragma: no cover
    _selftest()
