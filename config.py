"""
config.py
=========
Configuracion central del bot de valor (+EV) 1xBet vs Pinnacle.

Todas las variables se leen del archivo .env (o del entorno del sistema).
Los valores por defecto permiten arrancar el bot en modo demo sin claves.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Rutas del proyecto
# ---------------------------------------------------------------------------
BASE_DIR: Path = Path(__file__).resolve().parent
DATA_DIR: Path = BASE_DIR / "data"
LOG_DIR: Path = BASE_DIR / "logs"
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

ENV_FILE: Path = BASE_DIR / ".env"
load_dotenv(ENV_FILE)

DB_PATH: Path = DATA_DIR / "apuestas.db"
API_USAGE_PATH: Path = DATA_DIR / "api_usage.json"
LOG_PATH: Path = LOG_DIR / "bot.log"


# ---------------------------------------------------------------------------
# Helpers de entorno
# ---------------------------------------------------------------------------
def _streamlit_secrets() -> Dict[str, str]:
    """Lee st.secrets una sola vez, si Streamlit esta disponible.

    Se usa como fallback para Streamlit Cloud; en GitHub Actions y en local
    las variables de entorno tienen prioridad.
    """
    try:
        import streamlit as st

        return {str(key): str(value) for key, value in dict(st.secrets).items()}
    except Exception:  # fuera de Streamlit, sin secrets.toml, permisos, ...
        return {}


_ST_SECRETS: Dict[str, str] | None = None


def _secret(name: str) -> str:
    global _ST_SECRETS
    if _ST_SECRETS is None:
        _ST_SECRETS = _streamlit_secrets()
    return _ST_SECRETS.get(name, "")


def _get(name: str, default: str = "") -> str:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        raw = _secret(name) or None
    if raw is None:
        return default
    raw = str(raw).strip()
    return raw or default


def _get_float(name: str, default: float) -> float:
    raw = _get(name, "")
    if not raw:
        return default
    try:
        return float(raw.replace(",", "."))
    except ValueError:
        return default


def _get_int(name: str, default: int) -> int:
    raw = _get(name, "")
    if not raw:
        return default
    try:
        return int(float(raw.replace(",", ".")))
    except ValueError:
        return default


def _get_bool(name: str, default: bool = True) -> bool:
    raw = _get(name, "").lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "y", "si", "sí", "on"}


def _get_ids(name: str) -> Tuple[str, ...]:
    """Lista de identificadores separados por comas (se conservan como texto)."""
    raw = _get(name, "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


# ---------------------------------------------------------------------------
# Base de datos: SQLite local o Turso (libSQL) en la nube
# ---------------------------------------------------------------------------
# Si ambas existen, SignalDB y los contadores de presupuesto usan Turso.
# Si faltan, todo sigue funcionando contra data/apuestas.db y los JSON locales.
TURSO_DATABASE_URL: str = _get("TURSO_DATABASE_URL", "")
TURSO_AUTH_TOKEN: str = _get("TURSO_AUTH_TOKEN", "")


# ---------------------------------------------------------------------------
# Zona horaria
# ---------------------------------------------------------------------------
# Todo lo que el bot guarda/muestra (SQLite, ntfy, dashboard, logs y el reinicio
# diario del presupuesto) usa esta zona. OddsPapi trabaja SIEMPRE en UTC: la
# conversion se hace en timeutil.format_kickoff().
TIMEZONE_NAME: str = _get("TIMEZONE", "America/Argentina/Buenos_Aires")


def _load_timezone(name: str) -> Tuple[Any, bool]:
    """ZoneInfo de ``name``; si no existe (tzdata ausente) cae a UTC."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name), True
    except Exception:  # ZoneInfoNotFoundError, ValueError, OSError
        from datetime import timezone as _tz

        return _tz.utc, False


TIMEZONE, TIMEZONE_VALID = _load_timezone(TIMEZONE_NAME)
# Etiqueta corta que acompana a las horas: "2026-11-13 21:00 ART".
TIMEZONE_LABEL: str = _get("TIMEZONE_LABEL", "ART")


# ---------------------------------------------------------------------------
# Credenciales / OddsPapi v4
# ---------------------------------------------------------------------------
ODDSPAPI_API_KEY: str = _get("ODDSPAPI_API_KEY", "")
# Endpoint verificado de OddsPapi v4.
ODDSPAPI_BASE_URL: str = _get("ODDSPAPI_BASE_URL", "https://api.oddspapi.io").rstrip("/")
ODDSPAPI_FIXTURES_PATH: str = _get("ODDSPAPI_FIXTURES_PATH", "/v4/fixtures")
ODDSPAPI_ODDS_PATH: str = _get("ODDSPAPI_ODDS_PATH", "/v4/odds")
# v4 recibe la clave como parametro de query (?apiKey=...).
ODDSPAPI_AUTH_MODE: str = _get("ODDSPAPI_AUTH_MODE", "query").lower()
ODDSPAPI_BOOKMAKERS: str = _get("ODDSPAPI_BOOKMAKERS", "pinnacle,1xbet")
ODDSPAPI_WINDOW_HOURS: int = _get_int("ODDSPAPI_WINDOW_HOURS", 24)   # from=ahora, to=+24h
ODDSPAPI_EXTRA_PARAMS: str = _get("ODDSPAPI_EXTRA_PARAMS", "")
# IDs de mercado que corresponden al ganador del partido (opcional, por si el
# proveedor no devuelve bookmakerOutcomeId "1"/"X"/"2").
MATCH_WINNER_MARKET_IDS: Tuple[str, ...] = _get_ids("ODDSPAPI_MATCH_WINNER_MARKET_IDS")

# Catalogo de mercados (/v4/markets): da marketType, period y la LINEA exacta
# de cada marketId. Se cachea en disco para no gastar peticiones (1 llamada
# cada MARKETS_CACHE_TTL_DAYS dias; 0 si la cache sigue fresca).
ODDSPAPI_MARKETS_PATH: str = _get("ODDSPAPI_MARKETS_PATH", "/v4/markets")
MARKETS_CACHE_PATH: Path = DATA_DIR / "markets_cache.json"
MARKETS_CACHE_TTL_DAYS: int = max(0, _get_int("MARKETS_CACHE_TTL_DAYS", 7))
USE_MARKET_CATALOG: bool = _get_bool("USE_MARKET_CATALOG", True)

# ---------------------------------------------------------------------------
# API-Football (api-sports.io): fuente PARALELA, solo futbol
# ---------------------------------------------------------------------------
# Se consulta DESPUES de OddsPapi y NO consume su plan: tiene su propio
# contador persistente (data/apifootball_usage.json) y su propio tope diario.
# Sus cuotas pasan por el mismo motor (+EV), el mismo tope de cuota (MAX_ODDS)
# y la misma base de datos, asi que no hace falta ninguna logica nueva.
APIFOOTBALL_API_KEY: str = _get("APIFOOTBALL_API_KEY", "")
APIFOOTBALL_BASE_URL: str = _get(
    "APIFOOTBALL_BASE_URL", "https://v3.football.api-sports.io"
).rstrip("/")
APIFOOTBALL_FIXTURES_PATH: str = _get("APIFOOTBALL_FIXTURES_PATH", "/fixtures")
APIFOOTBALL_ODDS_PATH: str = _get("APIFOOTBALL_ODDS_PATH", "/odds")
APIFOOTBALL_STATISTICS_PATH: str = _get(
    "APIFOOTBALL_STATISTICS_PATH", "/fixtures/statistics"
)
APIFOOTBALL_ENABLED: bool = _get_bool("APIFOOTBALL_ENABLED", True)
# Plan gratuito: 100 peticiones/dia. 90 deja margen para reintentos.
APIFOOTBALL_DAILY_LIMIT: int = max(0, _get_int("APIFOOTBALL_DAILY_LIMIT", 90))
# Cuotas (/odds) por ejecucion: 28 + 1 de /fixtures = 29 peticiones por
# corrida. Las 3 rondas de launchd suman 87 de las 90 diarias.
APIFOOTBALL_CALLS_PER_RUN: int = max(0, _get_int("APIFOOTBALL_CALLS_PER_RUN", 28))
# Pausa entre llamadas (segundos): el plan gratuito limita peticiones/minuto.
APIFOOTBALL_PAUSE_SECONDS: float = max(
    0.0, _get_float("APIFOOTBALL_PAUSE_SECONDS", 6.5)
)
# Limite real del plan Free: 9 peticiones cada 62 s (margen sobre 10/min).
# El cliente espera lo necesario para no superarlo; la pausa anterior sigue
# siendo el minimo entre llamadas.
APIFOOTBALL_RATE_LIMIT_PER_MINUTE: int = max(
    0, _get_int("APIFOOTBALL_RATE_LIMIT_PER_MINUTE", 9)
)
APIFOOTBALL_RATE_LIMIT_WINDOW_SECONDS: float = max(
    1.0, _get_float("APIFOOTBALL_RATE_LIMIT_WINDOW_SECONDS", 62.0)
)
APIFOOTBALL_USAGE_PATH: Path = DATA_DIR / "apifootball_usage.json"

# Auto-liquidacion de paper trading: una senal pasa a revisarse cuando han
# pasado estas horas desde el inicio (o si su fecha ya es anterior a hoy).
AUTO_SETTLE_MIN_HOURS: float = max(0.0, _get_float("AUTO_SETTLE_MIN_HOURS", 2.0))

OPENROUTER_API_KEY: str = _get("OPENROUTER_API_KEY", "")
OPENROUTER_URL: str = _get("OPENROUTER_URL", "https://openrouter.ai/api/v1/chat/completions")
OPENROUTER_MODEL: str = _get("OPENROUTER_MODEL", "openai/gpt-6-luna")
OPENROUTER_FALLBACK_MODEL: str = _get("OPENROUTER_FALLBACK_MODEL", "deepseek/deepseek-v4.1-flash")
AI_FILTER_ENABLED: bool = _get_bool("AI_FILTER_ENABLED", True)

NTFY_TOPIC: str = _get("NTFY_TOPIC", "")
NTFY_SERVER: str = _get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOKEN: str = _get("NTFY_TOKEN", "")

# ---------------------------------------------------------------------------
# Banca y gestion de riesgo
# ---------------------------------------------------------------------------
BANKROLL_INICIAL: float = _get_float("BANKROLL_INICIAL", 500.0)

MIN_EV: float = _get_float("MIN_EV", 0.03)              # 3% de valor esperado minimo
KELLY_FRACTION: float = _get_float("KELLY_FRACTION", 0.25)  # Kelly fraccionado (1/4)
MAX_STAKE_PCT: float = _get_float("MAX_STAKE_PCT", 0.02)    # 2% del bankroll como maximo
MIN_STAKE_USD: int = _get_int("MIN_STAKE_USD", 1)       # stake minimo operativo

# ---------------------------------------------------------------------------
# Filtros de cordura sobre las cuotas
# ---------------------------------------------------------------------------
# MIN_ODDS/MAX_ODDS acotan la cuota de EJECUCION (la de 1xBet). Cualquier senal
# cuya cuota supere MAX_ODDS se descarta (tipicamente longshots, donde el devig
# proporcional infla el EV). NO se aplican a la referencia de Pinnacle: recortar
# ahi resultados del 1X2 romperia el devigging y el mercado entero se descartaria.
MIN_ODDS: float = _get_float("MIN_ODDS", 1.05)
MAX_ODDS: float = _get_float("MAX_ODDS", 3.0)
# Banda de cordura (mucho mas ancha) solo para las cuotas de Pinnacle.
MIN_REFERENCE_ODDS: float = _get_float("MIN_REFERENCE_ODDS", 1.01)
MAX_REFERENCE_ODDS: float = _get_float("MAX_REFERENCE_ODDS", 100.0)

# ---------------------------------------------------------------------------
# Presupuesto de peticiones a OddsPapi (plan gratuito: 8/dia y 250/mes)
# ---------------------------------------------------------------------------
# Limites ESTRICTOS: desde .env solo se pueden bajar, nunca subir.
DAILY_REQUEST_LIMIT: int = min(_get_int("DAILY_REQUEST_LIMIT", 8), 8)
MONTHLY_REQUEST_LIMIT: int = min(_get_int("MONTHLY_REQUEST_LIMIT", 250), 250)

# Cuotas (/v4/odds) que se pueden pedir en UNA ejecucion, sumando todos los
# deportes activos. Cada corrida gasta ademas 1 peticion de /v4/fixtures.
# Plan: 8/dia en 3 rondas (9:30, 13:30 y 18:00 VET) -> 1 fixtures + 2 cuotas
# por ronda, para que la primera corrida no se coma el presupuesto del dia.
MAX_ODDS_CALLS_PER_RUN: int = max(0, _get_int("MAX_ODDS_CALLS_PER_RUN", 2))
# Tope adicional por deporte (compatibilidad). Si no se define toma el tope por
# ejecucion; el limite real lo aplica OddsPapiClient en cada corrida.
MAX_FIXTURES_PER_SPORT: int = max(
    1, _get_int("MAX_FIXTURES_PER_SPORT", MAX_ODDS_CALLS_PER_RUN or 1)
)
REQUEST_TIMEOUT: int = _get_int("REQUEST_TIMEOUT", 20)
# Pausa preventiva antes de cada /v4/odds (segundos). Pedir cuotas justo despues
# de /v4/fixtures dispara 429 en el plan gratuito, y un 429 se reintenta: eso
# gasta peticiones extra que no podemos permitirnos. 0 la desactiva.
ODDS_PAUSE_SECONDS: float = max(0.0, _get_float("ODDS_PAUSE_SECONDS", 3.0))
MAX_RETRIES: int = _get_int("MAX_RETRIES", 2)
RETRY_BACKOFF: float = _get_float("RETRY_BACKOFF", 2.0)

# Los mercados secundarios (totales, handicaps, corners, tarjetas) llegan en la
# misma respuesta de /v4/odds, asi que analizarlos no gasta peticiones extra.
SECONDARY_MARKETS_ENABLED: bool = _get_bool("SECONDARY_MARKETS_ENABLED", True)

# ---------------------------------------------------------------------------
# Backtesting historico (backtest.py, Football-Data.co.uk)
# ---------------------------------------------------------------------------
# Temporadas como las nombra la web: "2425" = 2024/2025, "2526" = 2025/2026.
BACKTEST_URL: str = "https://www.football-data.co.uk/mmz4281/{season}/{league}.csv"
BACKTEST_LEAGUES: Tuple[str, ...] = _get_ids("BACKTEST_LEAGUES") or ("E0", "SP1", "I1", "D1")
BACKTEST_SEASONS: Tuple[str, ...] = _get_ids("BACKTEST_SEASONS") or ("2425", "2526")
BACKTEST_CACHE_DIR: Path = DATA_DIR / "backtest_cache"

# ---------------------------------------------------------------------------
# Casas de apuestas y deportes
# ---------------------------------------------------------------------------
REFERENCE_BOOK: str = "pinnacle"   # casa de referencia (mercado eficiente)
EXECUTION_BOOK: str = "1xbet"      # casa de ejecucion (donde apostamos)

# Deportes a escanear. La clave es interna (ASCII); "sportId" y "three_way"
# son los datos que espera OddsPapi v4 (/v4/fixtures?sportId=10).
#   - Fútbol     : sportId 10, mercado 1X2 (3 resultados).
#   - Baloncesto : sportId 11, mercado 1X2 sin empate (2 resultados).
SPORTS: Dict[str, Dict[str, Any]] = {
    "futbol": {
        "label": "Fútbol",
        "sportId": _get_int("ODDSPAPI_SPORT_ID_FUTBOL", 10),
        "three_way": True,
    },
    "baloncesto": {
        "label": "Baloncesto",
        "sportId": _get_int("ODDSPAPI_SPORT_ID_BALONCESTO", 11),
        "three_way": False,
    },
}

# Deportes que se escanean por defecto (SPORTS_ACTIVE=futbol o "all").
# El resto queda DESACTIVADO: no se consulta ni gasta peticiones, salvo que se
# pida explicitamente con --sport (util para probar baloncesto).
SPORTS_ACTIVE: Tuple[str, ...] = tuple(
    key for key in (value.lower() for value in _get_ids("SPORTS_ACTIVE")) if key in SPORTS
) or ("futbol",)

DEFAULT_SPORTS: Tuple[str, ...] = SPORTS_ACTIVE

# Etiquetas legibles del mercado principal
MARKET_LABELS: Dict[str, str] = {
    "h2h": "Ganador del partido",
    "1x2": "Ganador del partido",
    "moneyline": "Ganador del partido",
}

# Mercados secundarios: la clave interna es "familia:linea" (p.ej. total_goals:2.5).
# Todos son de 2 vias y se emparejan por linea exacta entre Pinnacle y 1xBet.
SECONDARY_MARKET_LABELS: Dict[str, str] = {
    "total_goals": "Goles Total",
    "total_points": "Puntos Total",
    "total_corners": "Córners Total",
    "total_corners_h1": "Córners 1ª Parte",
    "total_cards": "Tarjetas Total",
    "spread": "Handicap",
}

OUTCOME_LABELS: Dict[str, str] = {
    "HOME": "Local",
    "DRAW": "Empate",
    "AWAY": "Visitante",
    "OVER": "Over",
    "UNDER": "Under",
}

STATE_DEFAULT: str = "PENDIENTE"
VALID_STATES: Tuple[str, ...] = ("PENDIENTE", "GANADA", "PERDIDA", "NULA")


# ---------------------------------------------------------------------------
# Utilidades de configuracion
# ---------------------------------------------------------------------------
def market_label(market_key: str) -> str:
    """Etiqueta legible de una clave de mercado.

    - "h2h"              -> "Ganador del partido"
    - "total_goals:2.5"  -> "Goles Total 2.5"
    - "spread:-1.5"      -> "Handicap -1.5"
    """
    if market_key in MARKET_LABELS:
        return MARKET_LABELS[market_key]
    family, _, line = market_key.partition(":")
    base = SECONDARY_MARKET_LABELS.get(family, family.replace("_", " ").title())
    return f"{base} {line}".strip() if line else base


def sports_to_scan(selection: str | None = None) -> List[str]:
    """Devuelve la lista de deportes validos a escanear.

    Sin ``selection`` (o con "all") se usan los deportes ACTIVOS
    (``SPORTS_ACTIVE``; por defecto solo futbol). Un deporte desactivado solo
    se escanea si se pide explicitamente: ``--sport baloncesto``.
    """
    if not selection or selection.strip().lower() in {"all", "todo", "todos"}:
        return list(DEFAULT_SPORTS)

    requested = [s.strip().lower() for s in selection.split(",") if s.strip()]
    valid = [s for s in requested if s in SPORTS]
    return valid or list(DEFAULT_SPORTS)


def inactive_sports() -> List[str]:
    """Deportes conocidos pero desactivados (no se consultan por defecto)."""
    return [key for key in SPORTS if key not in DEFAULT_SPORTS]


def active_sports_text() -> str:
    """Texto breve para resumenes: 'Futbol (sportId=10)  [inactivo: Baloncesto]'."""
    activos = ", ".join(
        f"{SPORTS[key]['label']} (sportId={SPORTS[key]['sportId']})" for key in DEFAULT_SPORTS
    )
    inactivos = [sport_label(key) for key in inactive_sports()]
    return activos + (f"  [inactivo: {', '.join(inactivos)}]" if inactivos else "")


def sport_label(sport_key: str) -> str:
    """Etiqueta legible de un deporte."""
    return SPORTS.get(sport_key, {}).get("label", sport_key.capitalize())


def validation_issues() -> List[str]:
    """Lista de problemas de configuracion detectados (para mostrar al usuario)."""
    issues: List[str] = []
    if not ODDSPAPI_API_KEY:
        issues.append("ODDSPAPI_API_KEY vacia: no se podran descargar cuotas reales.")
    if not NTFY_TOPIC or "cambia-este-topic" in NTFY_TOPIC:
        issues.append("NTFY_TOPIC no configurado: las notificaciones push fallaran.")
    if AI_FILTER_ENABLED and not OPENROUTER_API_KEY:
        issues.append("OPENROUTER_API_KEY vacia: se usara el texto de respaldo sin IA.")
    if APIFOOTBALL_ENABLED and not APIFOOTBALL_API_KEY:
        issues.append(
            "APIFOOTBALL_API_KEY vacia: la fuente paralela de API-Football no se usara."
        )
    if not TIMEZONE_VALID:
        issues.append(
            f"TIMEZONE={TIMEZONE_NAME!r} no existe en el sistema: se usara UTC. "
            "Revisa el nombre IANA o instala tzdata."
        )
    return issues


def _offset_text() -> str:
    """Desplazamiento actual de la zona configurada, p.ej. ``UTC-3``."""
    offset = datetime.now(TIMEZONE).utcoffset()
    total = int(offset.total_seconds()) // 60 if offset is not None else 0
    sign = "+" if total >= 0 else "-"
    hours, minutes = divmod(abs(total), 60)
    return f"UTC{sign}{hours}" + (f":{minutes:02d}" if minutes else "")


def summary() -> str:
    """Resumen legible de la configuracion activa (sin exponer claves)."""
    lines = [
        "Configuracion activa",
        "-------------------",
        f"Bankroll inicial : {BANKROLL_INICIAL:.2f} USD",
        f"EV minimo        : {MIN_EV * 100:.1f}%",
        f"Kelly fraccionado: {KELLY_FRACTION:.2f}",
        f"Stake maximo     : {MAX_STAKE_PCT * 100:.1f}% del bankroll",
        f"Cuotas admitidas : ejecucion {MIN_ODDS:.2f}-{MAX_ODDS:.2f} | "
        f"referencia {MIN_REFERENCE_ODDS:.2f}-{MAX_REFERENCE_ODDS:.2f}",
        f"Limite peticiones: {DAILY_REQUEST_LIMIT}/dia, {MONTHLY_REQUEST_LIMIT}/mes",
        f"Zona horaria     : {TIMEZONE_NAME} ({TIMEZONE_LABEL}, "
        f"{_offset_text()})" + ("" if TIMEZONE_VALID else "  [!] no valida, se usa UTC"),
        f"OddsPapi base    : {ODDSPAPI_BASE_URL}{ODDSPAPI_FIXTURES_PATH} -> {ODDSPAPI_ODDS_PATH}",
        f"API-Football     : {APIFOOTBALL_BASE_URL} "
        f"({'activa' if APIFOOTBALL_ENABLED and APIFOOTBALL_API_KEY else 'inactiva'}, "
        f"{APIFOOTBALL_DAILY_LIMIT}/dia, {APIFOOTBALL_CALLS_PER_RUN}/corrida, "
        f"pausa {APIFOOTBALL_PAUSE_SECONDS:.1f}s, "
        f"max {APIFOOTBALL_RATE_LIMIT_PER_MINUTE}/"
        f"{APIFOOTBALL_RATE_LIMIT_WINDOW_SECONDS:.0f}s)",
        f"Casas            : ref={REFERENCE_BOOK}, ejecucion={EXECUTION_BOOK}",
        f"Deportes activos : {active_sports_text()}",
        f"Cuotas por corrida: {MAX_ODDS_CALLS_PER_RUN} (+1 de fixtures = "
        f"{MAX_ODDS_CALLS_PER_RUN + 1} peticiones por ejecucion, "
        f"pausa {ODDS_PAUSE_SECONDS:.0f}s antes de cada consulta de cuotas)",
        f"OpenRouter       : {OPENROUTER_MODEL} -> fallback {OPENROUTER_FALLBACK_MODEL}",
        f"ntfy servidor    : {NTFY_SERVER}",
        f"Catalogo mercados: {MARKETS_CACHE_PATH.name} (TTL {MARKETS_CACHE_TTL_DAYS}d, "
        f"{'activo' if USE_MARKET_CATALOG else 'desactivado'})",
        f"Base de datos    : {DB_PATH}",
    ]
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover
    print(summary())
    for issue in validation_issues():
        print(f"[!] {issue}")
