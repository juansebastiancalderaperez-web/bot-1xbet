"""
oddspapi_client.py
==================
Cliente de **OddsPapi v4** con control estricto del presupuesto de peticiones.

Flujo verificado contra la API real:

    1. GET /v4/fixtures?apiKey=...&sportId=10&from=...&to=...       (1 peticion)
       - sportId 10 = futbol, 11 = baloncesto
       - from = ahora en UTC (YYYY-MM-DDTHH:MM:SSZ), to = from + 24 h
    2. Se descartan los fixtures con hasOdds != True, statusName != "Pre-Game",
       inicio UTC <= ahora + 5 minutos o hora placeholder 00:00:00 UTC.
    3. Por cada fixture (parando en cuanto budget.remaining_today <= 0):
       GET /v4/odds?apiKey=...&fixtureId=...&bookmakers=pinnacle,1xbet (1 peticion)
    4. Estructura de /v4/odds:

           data.bookmakerOdds["pinnacle"]["markets"][n]["outcomes"][m]
               ["bookmakerOutcomeId"] = "1" | "X" | "2" | ...
               ["active"]             = true
               ["players"]["0"]["price"] = 2.05

       Solo se aceptan resultados con active == True y price > 1.0.

Mercados que se extraen de esa MISMA respuesta (sin peticiones extra):

    - h2h / 1X2 / Moneyline (3 vias en futbol, 2 en baloncesto).
    - Totales de goles (futbol) o puntos (baloncesto).
    - Handicaps asiaticos / spreads.
    - Corners totales y corners de la 1a parte.
    - Tarjetas / amonestaciones totales.

Los secundarios son todos de 2 vias y se emparejan por **tipo normalizado +
linea numerica exacta** (p.ej. "total_corners:9.5"). Solo se publican si
Pinnacle y 1xBet cotizan la misma linea con los dos resultados completos, de
modo que el devigging multiplicativo sea correcto. La linea se lee de campos
explicitos (line/points/handicap/...), de bookmakerMarketId o de los metadatos
del mercado.

Solo las respuestas HTTP reales de OddsPapi cuentan en RequestBudget (tambien
los reintentos que obtuvieron respuesta, p.ej. 429 o 5xx), que persiste en
data/api_usage.json con tope diario (8) y mensual (250). Si la peticion no
llega a salir (DNS caido, Wi-Fi desconectada al despertar la Mac, timeout) no
se descuenta nada: esos fallos esperan 15 s antes de cada reintento, con un
maximo de 3 intentos.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import requests

import config
import state_store
import timeutil

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Excepciones
# ---------------------------------------------------------------------------
class OddsPapiError(RuntimeError):
    """Error generico del proveedor."""


class BudgetExceeded(OddsPapiError):
    """Se ha alcanzado el limite diario o mensual de peticiones."""


class AuthError(OddsPapiError):
    """API key invalida o sin permisos."""


# ---------------------------------------------------------------------------
# Normalizacion de texto
# ---------------------------------------------------------------------------
def _norm(text: Any) -> str:
    """Minusculas, sin acentos y sin espacios sobrantes."""
    if text is None:
        return ""
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.lower().replace("_", " ").replace("-", " ").split())


_BOOK_ALIASES = {
    "pinnacle": "pinnacle",
    "pinnaclesports": "pinnacle",
    "pinnacle sports": "pinnacle",
    "1xbet": "1xbet",
    "1 xbet": "1xbet",
    "onexbet": "1xbet",
    "1xbetch": "1xbet",
    "xbet": "1xbet",
}

_OUTCOME_ALIASES = {
    "home": "HOME",
    "1": "HOME",
    "local": "HOME",
    "home team": "HOME",
    "equipo local": "HOME",
    "casa": "HOME",
    "participant1": "HOME",
    "participant 1": "HOME",
    "away": "AWAY",
    "2": "AWAY",
    "visitante": "AWAY",
    "away team": "AWAY",
    "equipo visitante": "AWAY",
    "fuera": "AWAY",
    "participant2": "AWAY",
    "participant 2": "AWAY",
    "draw": "DRAW",
    "x": "DRAW",
    "empate": "DRAW",
    "tie": "DRAW",
}

_MARKET_ALIASES = {
    "h2h": "h2h",
    "moneyline": "h2h",
    "ml": "h2h",
    "1x2": "h2h",
    "match winner": "h2h",
    "matchwinner": "h2h",
    "winner": "h2h",
    "ganador": "h2h",
    "ganador del partido": "h2h",
    "to win": "h2h",
    "12": "h2h",
}

# Familias de mercado secundario (siempre 2 vias: OVER/UNDER o HOME/AWAY).
_TOTAL_FAMILIES = (
    "total_goals",
    "total_points",
    "total_corners",
    "total_corners_h1",
    "total_cards",
)
_SECONDARY_FAMILIES = _TOTAL_FAMILIES + ("spread",)

# Nombres de mercado que corresponden al ganador del partido.
_WINNER_MARKET_NAMES = {
    "h2h", "1x2", "1 x 2", "12", "match winner", "matchwinner", "winner",
    "moneyline", "money line", "ml", "ganador", "ganador del partido",
    "to win", "full time result", "fulltime result", "result",
    "winner incl overtime", "winner including overtime",
    "3 way", "3way", "three way", "match result", "game winner",
    "1x2 full time", "full time 1x2", "moneyline 3 way",
}

_ID_TO_OUTCOME = {"1": "HOME", "X": "DRAW", "2": "AWAY"}
_POSITIONS_3 = ("HOME", "DRAW", "AWAY")
_POSITIONS_2 = ("HOME", "AWAY")

_PREGAME_STATUSES = {"pre game", "pregame", "not started", "notstarted", "ns", "scheduled"}
_FIRST_HALF_HINTS = ("1st half", "first half", "1h", "h1", "half 1", "1 half",
                     "primera parte", "1 parte", "mitad")
_SECOND_HALF_HINTS = ("2nd half", "second half", "2h", "h2", "half 2", "2 parte",
                      "segunda parte")


def normalize_book_name(name: Any) -> str:
    return _BOOK_ALIASES.get(_norm(name), _norm(name).replace(" ", ""))


def canonical_outcome(name: Any, home: str = "", away: str = "") -> Optional[str]:
    """Mapea el nombre de un resultado a HOME / DRAW / AWAY (parser legacy)."""
    key = _norm(name)
    if key in _OUTCOME_ALIASES:
        return _OUTCOME_ALIASES[key]
    if home and key == _norm(home):
        return "HOME"
    if away and key == _norm(away):
        return "AWAY"
    return None


def canonical_market(name: Any) -> Optional[str]:
    key = _norm(name)
    return _MARKET_ALIASES.get(key)


def _total_side(name: Any) -> Optional[str]:
    """OVER / UNDER a partir de un nombre o id de outcome."""
    key = _norm(name)
    if not key:
        return None
    first = key.split()[0]
    if first in ("o", "over", "mas", "plus") or key.startswith("over"):
        return "OVER"
    if first in ("u", "under", "menos", "minus") or key.startswith("under"):
        return "UNDER"
    return None


# ---------------------------------------------------------------------------
# Modelo de datos
# ---------------------------------------------------------------------------
@dataclass
class EventOdds:
    """Cuotas normalizadas de un evento.

    ``odds`` = {mercado: {resultado: {casa: cuota}}}

    La clave de mercado es "h2h" o "familia:linea" (p.ej. "total_goals:2.5",
    "total_corners:9.5", "spread:-1.5"). Incluir la linea evita que dos
    mercados distintos (2.5 y 3.5) se mezclen y permite deduplicar en SQLite.

    ``start_time`` ya viene convertido a hora local legible desde el UTC de
    OddsPapi: "YYYY-MM-DD HH:MM ART" (America/Argentina/Buenos_Aires, UTC-3).
    """

    sport: str
    league: str
    home: str
    away: str
    start_time: str
    odds: Dict[str, Dict[str, Dict[str, float]]] = field(default_factory=dict)
    event_id: str = ""
    # ISO UTC original de OddsPapi/API-Football (start_time es la version local
    # legible). El filtro pre-partido usa SIEMPRE este campo.
    start_time_utc: str = ""

    @property
    def label(self) -> str:
        return f"{self.home} vs {self.away}"

    def markets(self) -> List[str]:
        """Claves de mercado disponibles, con 'h2h' siempre primero."""
        keys = sorted(self.odds)
        if "h2h" in keys:
            keys.remove("h2h")
            keys.insert(0, "h2h")
        return keys

    def prices(self, book: str, market: str = "h2h") -> Dict[str, float]:
        """Cuotas de una casa en un mercado: {"HOME": 2.1, ...}."""
        book = normalize_book_name(book)
        result: Dict[str, float] = {}
        for outcome, books in self.odds.get(market, {}).items():
            price = books.get(book)
            if price and price > 1.0:
                result[outcome] = float(price)
        return result

    def has_both_books(self, market: str = "h2h") -> bool:
        return len(self.prices(config.REFERENCE_BOOK, market)) >= 2 and len(
            self.prices(config.EXECUTION_BOOK, market)
        ) >= 1

    def has_any_market(self) -> bool:
        return any(self.has_both_books(market_key) for market_key in self.markets())

    def secondary_markets(self) -> List[str]:
        return [key for key in self.markets() if key != "h2h"]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sport": self.sport,
            "league": self.league,
            "home": self.home,
            "away": self.away,
            "start_time": self.start_time,
            "start_time_utc": self.start_time_utc,
            "event_id": self.event_id,
            "odds": self.odds,
        }


@dataclass
class Fixture:
    """Evento devuelto por /v4/fixtures."""

    fixture_id: str
    sport_id: Optional[int]
    home: str
    away: str
    start_time: str = ""
    league: str = ""
    status: str = ""
    has_odds: bool = False
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def label(self) -> str:
        return f"{self.home} vs {self.away}"

    @property
    def is_pregame(self) -> bool:
        """Solo eventos Pre-Game con cuotas disponibles."""
        return self.has_odds and _norm(self.status) in _PREGAME_STATUSES

    @property
    def start_time_local(self) -> str:
        """Inicio legible en hora local: "YYYY-MM-DD HH:MM ART" (UTC-3).

        ``start_time`` se conserva en ISO UTC porque el orden cronologico y la
        ventana de /v4/fixtures trabajan en UTC; esto es solo para mostrar.
        """
        return timeutil.format_kickoff(self.start_time)


# ---------------------------------------------------------------------------
# Helpers genericos
# ---------------------------------------------------------------------------
def _first(raw: Mapping[str, Any], keys: Iterable[str], default: Any = None) -> Any:
    for key in keys:
        if key in raw and raw[key] not in (None, ""):
            return raw[key]
    return default


def _first_number(raw: Mapping[str, Any], keys: Iterable[str]) -> Optional[float]:
    for key in keys:
        value = raw.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.replace(",", "."))
            except ValueError:
                continue
    return None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "si", "sí", "on"}
    return False


def _name_of(value: Any) -> str:
    """Nombre legible de un campo que puede ser str o dict {"name": ...}."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return str(_first(value, ("name", "leagueName", "tournamentName", "title", "key"), "") or "").strip()
    return ""


def _iso_utc(moment: datetime) -> str:
    """Formato ISO que exige v4: 2025-06-01T20:00:00Z."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


PREGAME_MARGIN_MINUTES = 5


def parse_utc_datetime(value: Any) -> Optional[datetime]:
    """Interpreta ISO UTC, ISO con zona o una hora local ya formateada."""
    text = str(value or "").strip()
    if not text:
        return None
    moment = timeutil.parse_moment(text)
    if moment is not None:
        return moment.astimezone(timezone.utc)
    match = re.match(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})", text)
    if not match:
        return None
    try:
        naive = datetime.strptime(
            f"{match.group(1)} {match.group(2)}", "%Y-%m-%d %H:%M"
        )
    except ValueError:
        return None
    return naive.replace(tzinfo=config.TIMEZONE).astimezone(timezone.utc)


def is_midnight_utc(value: Any) -> bool:
    """True si la hora es exactamente 00:00:00 UTC (fecha sin hora real)."""
    return bool(
        re.search(r"[T ]00:00:00(?:\.\d+)?Z?$", str(value or "").strip(), re.I)
    )


def starts_after_cutoff(
    start_value: Any,
    now: Optional[datetime] = None,
    margin_minutes: int = PREGAME_MARGIN_MINUTES,
) -> bool:
    """True solo si el inicio UTC es estrictamente > ahora + margen.

    Descarta fechas invalidas, ya iniciadas, en el margen de seguridad y
    placeholders de medianoche UTC (``00:00:00``) que no permiten saber la hora
    real del partido.
    """
    text = str(start_value or "").strip()
    if not text or is_midnight_utc(text):
        return False
    moment = parse_utc_datetime(text)
    if moment is None:
        return False
    reference = now or datetime.now(timezone.utc)
    return moment > reference + timedelta(minutes=max(0, int(margin_minutes)))



_LIST_KEYS = ("data", "events", "fixtures", "results", "items", "matches", "response", "payload")


def _find_event_list(payload: Any, depth: int = 0) -> List[Any]:
    """Localiza la lista de elementos dentro de respuestas con envoltorios."""
    if depth > 4:
        return []
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in _LIST_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                return value
        for key in _LIST_KEYS:
            value = payload.get(key)
            if isinstance(value, dict):
                found = _find_event_list(value, depth + 1)
                if found:
                    return found
        for value in payload.values():
            if isinstance(value, list) and value and isinstance(value[0], dict):
                return value
    return []


# ---------------------------------------------------------------------------
# Parseo de /v4/fixtures
# ---------------------------------------------------------------------------
def _parse_fixture(raw: Mapping[str, Any]) -> Optional[Fixture]:
    fixture_id = _first(raw, ("fixtureId", "fixture_id", "id", "eventId", "event_id"))
    home = _first(
        raw,
        ("participant1Name", "participant1_name", "participant1", "homeTeam", "home_team", "home"),
    )
    away = _first(
        raw,
        ("participant2Name", "participant2_name", "participant2", "awayTeam", "away_team", "away"),
    )

    participants = raw.get("participants")
    if (not home or not away) and isinstance(participants, list):
        names = [p.get("name") for p in participants if isinstance(p, dict) and p.get("name")]
        if len(names) >= 2:
            home = home or names[0]
            away = away or names[1]

    if fixture_id in (None, "") or not home or not away:
        return None

    league = ""
    for key in ("leagueName", "league", "competitionName", "competition", "tournamentName",
                "tournament", "categoryName", "category"):
        league = _name_of(raw.get(key))
        if league:
            break

    status = _first(raw, ("statusName", "status_name", "status", "state"), "")
    if isinstance(status, dict):
        status = _name_of(status)
    status = str(status or "").strip()

    start_time = _first(
        raw,
        ("startTime", "start_time", "startDate", "start_date", "commenceTime",
         "commence_time", "kickoff", "date"),
        "",
    )

    sport_value = _first_number(raw, ("sportId", "sport_id"))

    return Fixture(
        fixture_id=str(fixture_id),
        sport_id=int(sport_value) if sport_value is not None else None,
        home=str(home).strip(),
        away=str(away).strip(),
        start_time=str(start_time or ""),
        league=league,
        status=status,
        has_odds=_as_bool(_first(raw, ("hasOdds", "has_odds"), False)),
        raw=dict(raw),
    )


def parse_fixtures(payload: Any) -> List[Fixture]:
    """Parsea /v4/fixtures y descarta entradas incompletas."""
    fixtures: List[Fixture] = []
    for raw in _find_event_list(payload):
        if not isinstance(raw, dict):
            continue
        try:
            fixture = _parse_fixture(raw)
        except Exception as exc:  # un fixture roto no debe tumbar el escaneo
            logger.debug("Fixture descartado por error de parseo: %s", exc)
            continue
        if fixture is not None:
            fixtures.append(fixture)
    return fixtures


# ---------------------------------------------------------------------------
# Parseo de /v4/odds: estructura comun
# ---------------------------------------------------------------------------
def _odds_root(payload: Any) -> Mapping[str, Any]:
    """Devuelve el dict que contiene bookmakerOdds (tolera envoltorios)."""
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    if isinstance(data, dict) and ("bookmakerOdds" in data or "bookmakerodds" in data):
        return data
    return payload


def _bookmaker_odds_map(payload: Any) -> Dict[str, Any]:
    """{casa_normalizada: bloque_de_cuotas} desde data.bookmakerOdds."""
    root = _odds_root(payload)
    raw = None
    if isinstance(root, Mapping):
        raw = root.get("bookmakerOdds")
        if raw is None:
            raw = root.get("bookmakerodds")
    if raw is None:
        return {}

    result: Dict[str, Any] = {}
    if isinstance(raw, dict):
        for name, value in raw.items():
            book = normalize_book_name(name)
            if book:
                result[book] = value
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = _first(item, ("bookmaker", "bookmakerName", "bookmaker_key", "key", "name", "slug"))
            book = normalize_book_name(name)
            if book:
                result[book] = item
    return result


def _markets_of(book_value: Any) -> Any:
    if isinstance(book_value, dict):
        for key in ("markets", "odds", "prices"):
            nested = book_value.get(key)
            if nested is not None:
                return nested
        return book_value
    return book_value


def _iter_markets(markets: Any) -> Iterable[Tuple[str, Dict[str, Any]]]:
    """Itera (market_key, mercado) tanto si markets es dict como lista."""
    if isinstance(markets, dict):
        for key, value in markets.items():
            if isinstance(value, dict):
                yield str(key), value
            elif isinstance(value, list):
                yield str(key), {"outcomes": value}
    elif isinstance(markets, list):
        for item in markets:
            if not isinstance(item, dict):
                continue
            market_id = _first(item, ("marketId", "market_id", "id", "key"))
            yield (str(market_id) if market_id is not None else ""), item


def _collect_outcomes(market: Mapping[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """Lista ordenada de (clave, outcome) de un mercado."""
    raw = market.get("outcomes")
    if raw is None:
        raw = market.get("selections") or market.get("prices")

    items: List[Tuple[str, Dict[str, Any]]] = []
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, dict):
                items.append((str(key), value))
    elif isinstance(raw, list):
        for index, value in enumerate(raw):
            if isinstance(value, dict):
                items.append((str(index), value))
    return items


def _outcome_id(outcome: Mapping[str, Any]) -> Optional[str]:
    for key in ("bookmakerOutcomeId", "bookmaker_outcome_id", "outcomeId", "outcome_id", "id"):
        value = outcome.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            continue
        text = str(value).strip().upper()
        if text:
            return text
    return None


def _outcome_name(outcome: Mapping[str, Any]) -> str:
    return str(
        _first(outcome, ("name", "label", "title", "selection", "outcomeName", "description"), "") or ""
    ).strip()


def _price_from_outcome(outcome: Mapping[str, Any]) -> Optional[float]:
    """players["0"]["price"] si el outcome (y el jugador) estan activos."""
    if outcome.get("active") is False:
        return None

    players = outcome.get("players")
    player: Optional[Mapping[str, Any]] = None
    if isinstance(players, dict):
        candidate = players.get("0")
        if isinstance(candidate, dict):
            player = candidate
        else:
            player = next((p for p in players.values() if isinstance(p, dict)), None)
    elif isinstance(players, list):
        player = next((p for p in players if isinstance(p, dict)), None)

    price: Optional[float] = None
    if isinstance(player, dict):
        if player.get("active") is False:
            return None
        price = _first_number(player, ("price", "odds", "decimal", "value"))
    if price is None:
        price = _first_number(outcome, ("price", "odds", "decimal", "value"))

    if price is None or not math.isfinite(price) or price <= 1.0:
        return None
    return price


def _market_name(market: Mapping[str, Any], fallback_key: str = "") -> str:
    for key in ("marketName", "market_name", "name", "market", "title", "label", "type"):
        value = market.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            name = _name_of(value)
            if name:
                return name
    return fallback_key


def _market_id(market: Mapping[str, Any], fallback_key: str = "") -> str:
    for key in ("marketId", "market_id", "id", "key"):
        value = market.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            continue
        text = str(value).strip()
        if text:
            return text
    return fallback_key


# ---------------------------------------------------------------------------
# Catalogo de mercados (/v4/markets): marketType, period y LINEA exactos
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MarketMeta:
    """Entrada del catalogo de OddsPapi para un ``marketId`` concreto.

    En v4 el JSON de cuotas trae ``markets`` como dict {marketId: {...}} y
    ``outcomes`` como dict {outcomeId: {...}}, sin nombres legibles. El catalogo
    es la unica fuente fiable de:
        - ``market_type``: "1x2", "totals", "totals-corners", "spreads", ...
        - ``period``: "fulltime", "p1", "p2", "result", "p1+p2", ...
        - ``line``: campo ``handicap`` (2.5, -1.5, 214.5, ...)
        - ``outcomes``: outcomeId -> "1"/"X"/"2"/"Over"/"Under"
    """

    market_id: str
    name: str
    market_type: str
    period: str
    line: Optional[float]
    sport_id: Optional[int]
    outcomes: Mapping[str, str] = field(default_factory=dict)

    @property
    def is_full_time(self) -> bool:
        """Partido completo (futbol "fulltime", baloncesto "result")."""
        return self.period in ("fulltime", "result")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "type": self.market_type,
            "period": self.period,
            "line": self.line,
            "sport": self.sport_id,
            "outcomes": dict(self.outcomes),
        }


Catalog = Mapping[str, MarketMeta]

_H2H_TYPES = ("1x2", "moneyline")


def catalog_from_payload(
    payload: Any, sport_ids: Optional[Iterable[int]] = None
) -> Dict[str, MarketMeta]:
    """Construye {marketId: MarketMeta} desde la respuesta de /v4/markets."""
    allowed = {int(s) for s in sport_ids} if sport_ids else None
    catalog: Dict[str, MarketMeta] = {}

    for raw in _find_event_list(payload):
        if not isinstance(raw, dict):
            continue
        market_id = raw.get("marketId", raw.get("market_id"))
        if market_id is None:
            continue
        sport_id = raw.get("sportId", raw.get("sport_id"))
        try:
            sport_int: Optional[int] = int(sport_id) if sport_id is not None else None
        except (TypeError, ValueError):
            sport_int = None
        if allowed is not None and sport_int not in allowed:
            continue

        outcomes: Dict[str, str] = {}
        for outcome in raw.get("outcomes") or []:
            if not isinstance(outcome, dict):
                continue
            oid = outcome.get("outcomeId", outcome.get("outcome_id"))
            name = outcome.get("outcomeName", outcome.get("outcome_name"))
            if oid is not None and name is not None:
                outcomes[str(oid)] = str(name).strip()

        catalog[str(market_id)] = MarketMeta(
            market_id=str(market_id),
            name=str(raw.get("marketName") or raw.get("market_name") or "").strip(),
            market_type=str(raw.get("marketType") or raw.get("market_type") or "").strip().lower(),
            period=str(raw.get("period") or "").strip().lower(),
            line=_first_number(raw, ("handicap", "line", "points")),
            sport_id=sport_int,
            outcomes=outcomes,
        )
    return catalog


def save_catalog(
    path: str | Path,
    catalog: Mapping[str, MarketMeta],
    sport_ids: Optional[Iterable[int]] = None,
) -> None:
    """Guarda el catalogo en formato compacto (solo los deportes configurados)."""
    payload = {
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sport_ids": sorted({int(s) for s in sport_ids}) if sport_ids else [],
        "markets": {mid: meta.to_dict() for mid, meta in catalog.items()},
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )


def load_catalog(
    path: str | Path,
    ttl_days: int,
    sport_ids: Optional[Iterable[int]] = None,
) -> Dict[str, MarketMeta]:
    """Carga el catalogo cacheado; {} si no existe, esta caducado o corrupto.

    Acepta tanto el formato compacto propio como una respuesta cruda de
    /v4/markets (lista), que se normaliza y se vuelve a guardar.
    """
    target = Path(path)
    if not target.exists():
        return {}
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("Catalogo de mercados ilegible en %s; se ignorara.", target)
        return {}

    # Respuesta cruda de /v4/markets (lista de 70k mercados): se reutiliza.
    if not isinstance(payload, dict) or "markets" not in payload:
        catalog = catalog_from_payload(payload, sport_ids)
        if catalog:
            try:
                save_catalog(target, catalog, sport_ids)
            except OSError:
                pass
        return catalog

    fetched_at = payload.get("fetched_at")
    if not fetched_at:
        return {}
    try:
        stamp = datetime.fromisoformat(str(fetched_at))
    except ValueError:
        return {}
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - stamp > timedelta(days=max(0, ttl_days)):
        logger.info("Catalogo de mercados caducado (mas de %d dias).", ttl_days)
        return {}

    catalog = {}
    for market_id, item in (payload.get("markets") or {}).items():
        if not isinstance(item, dict):
            continue
        catalog[str(market_id)] = MarketMeta(
            market_id=str(market_id),
            name=str(item.get("name") or ""),
            market_type=str(item.get("type") or "").strip().lower(),
            period=str(item.get("period") or "").strip().lower(),
            line=item.get("line"),
            sport_id=item.get("sport"),
            outcomes={str(k): str(v) for k, v in (item.get("outcomes") or {}).items()},
        )
    return catalog


def _book_available(book_value: Any) -> bool:
    """False si la casa esta suspendida o inactiva para el partido."""
    if isinstance(book_value, dict):
        if book_value.get("suspended") is True:
            return False
        if book_value.get("bookmakerIsActive") is False:
            return False
    return True


def _side_from_catalog_name(name: str) -> Optional[str]:
    """Traduce el nombre del catalogo ("1", "X", "2", "Over", "Under")."""
    key = _norm(name)
    if key in ("1", "home", "local"):
        return "HOME"
    if key in ("2", "away", "visitante"):
        return "AWAY"
    if key in ("x", "draw", "empate"):
        return "DRAW"
    if key.startswith("over"):
        return "OVER"
    if key.startswith("under"):
        return "UNDER"
    return None


def _prices_from_catalog(market: Mapping[str, Any], meta: MarketMeta) -> Dict[str, float]:
    """{lado: cuota} usando los nombres del catalogo y respetando marketActive."""
    if market.get("marketActive") is False:
        return {}
    prices: Dict[str, float] = {}
    for outcome_key, outcome in _collect_outcomes(market):
        name = meta.outcomes.get(str(outcome_key))
        if not name:
            continue
        side = _side_from_catalog_name(name)
        if side is None or side in prices:
            continue
        price = _price_from_outcome(outcome)
        if price is not None:
            prices[side] = price
    return prices


def _family_from_meta(meta: MarketMeta, is_basketball: bool) -> Optional[str]:
    """Familia interna ("h2h", "total_goals:...") a partir del catalogo."""
    market_type = meta.market_type
    if market_type in _H2H_TYPES:
        return "h2h"
    if market_type.startswith("teamtotals"):
        return None
    if market_type in ("spreads-european", "correctscore", "exactscore"):
        return None

    if market_type == "totals":
        if not meta.is_full_time:
            return None
        return "total_points" if is_basketball else "total_goals"
    if market_type == "totals-corners":
        if meta.is_full_time:
            return "total_corners"
        return "total_corners_h1" if meta.period.startswith("p1") else None
    if market_type == "totals-bookings":
        return "total_cards" if meta.is_full_time else None
    if market_type == "spreads":
        return "spread" if meta.is_full_time else None
    return None


# ---------------------------------------------------------------------------
# Parseo de /v4/odds: ganador del partido (h2h)
# ---------------------------------------------------------------------------
_SECONDARY_WORDS = {
    "total", "totals", "over", "under", "handicap", "handicaps", "spread", "spreads",
    "asian", "hcp", "corner", "corners", "card", "cards", "booking", "bookings",
    "tarjetas", "amonestaciones", "goles", "puntos",
}


def _looks_secondary(market: Mapping[str, Any], fallback_key: str = "") -> bool:
    """True si el mercado es de totales/handicap/corners/tarjetas (no ganador)."""
    pieces: List[str] = []
    for key in ("marketName", "market_name", "name", "market", "title", "description",
                "marketDescription", "type", "bookmakerMarketId", "bookmaker_market_id"):
        value = market.get(key)
        if isinstance(value, str) and value.strip():
            pieces.append(value)
    if fallback_key:
        pieces.append(str(fallback_key))
    text = _norm(" | ".join(pieces))
    if not text:
        return False
    words = set(text.replace("/", " ").replace(".", " ").split())
    return bool(words & _SECONDARY_WORDS)


def _select_winner_market(
    markets: Any, three_way: bool
) -> Optional[List[Tuple[str, Dict[str, Any]]]]:
    """Elige el mercado de ganador del partido y devuelve sus outcomes ordenados."""
    expected = 3 if three_way else 2
    canonical = {"1", "X", "2"} if three_way else {"1", "2"}
    configured = set(config.MATCH_WINNER_MARKET_IDS)

    best: Optional[List[Tuple[str, Dict[str, Any]]]] = None
    best_score = 0
    first_expected: Optional[Tuple[int, Mapping[str, Any], List[Tuple[str, Dict[str, Any]]]]] = None

    for index, (key, market) in enumerate(_iter_markets(markets)):
        outcomes = _collect_outcomes(market)
        if len(outcomes) != expected:
            continue
        # En deportes de 2 vias, un spread/total tambien tiene 2 outcomes con
        # ids 1/2: hay que descartarlo para no confundirlo con el ganador.
        if _looks_secondary(market, key):
            continue
        if first_expected is None:
            first_expected = (index, market, outcomes)

        ids = [_outcome_id(outcome) for _, outcome in outcomes]
        score = 0
        if all(ids) and set(ids) == canonical:
            score = 100                                   # IDs 1 / X / 2 exactos
        elif _market_id(market, key) in configured:
            score = 90                                    # marketId configurado
        elif _norm(_market_name(market, key)) in _WINNER_MARKET_NAMES:
            score = 80                                    # nombre reconocible

        if score > best_score:
            best_score = score
            best = outcomes

    if best is not None:
        return best

    # Ultimo recurso: el primer mercado de la lista con el numero de resultados
    # esperado (los bookmakers suelen poner el mercado principal primero).
    # Solo si ese mercado NO trae nombre: si lo trae y no es de ganador (por
    # ejemplo "Double Chance"), se descarta para no etiquetar mal los lados.
    if first_expected is not None and first_expected[0] == 0:
        if _market_name(first_expected[1], ""):
            logger.debug(
                "Mercado 0 con nombre no reconocible (%s); no se usa como ganador.",
                _market_name(first_expected[1]),
            )
            return None
        logger.debug("Mercado ganador inferido por posicion (sin nombre).")
        return first_expected[2]
    return None


def parse_match_winner(markets: Any, three_way: bool) -> Dict[str, float]:
    """Cuotas HOME/DRAW/AWAY del mercado ganador de un bookmaker."""
    outcomes = _select_winner_market(markets, three_way)
    if not outcomes:
        return {}

    prices: List[float] = []
    ids: List[Optional[str]] = []
    for _, outcome in outcomes:
        price = _price_from_outcome(outcome)
        if price is None:
            return {}
        prices.append(price)
        ids.append(_outcome_id(outcome))

    canonical = {"1", "X", "2"} if three_way else {"1", "2"}
    if all(ids) and set(ids) == canonical:
        return {_ID_TO_OUTCOME[oid]: price for oid, price in zip(ids, prices) if oid in _ID_TO_OUTCOME}

    positions = _POSITIONS_3 if three_way else _POSITIONS_2
    return dict(zip(positions, prices))


def _h2h_prices(
    book_value: Any, three_way: bool, catalog: Optional[Catalog] = None
) -> Dict[str, float]:
    """Cuotas del ganador del partido en una casa, vía catálogo o heurística."""
    if not _book_available(book_value):
        return {}
    markets = _markets_of(book_value)
    expected = 3 if three_way else 2

    if catalog:
        preferred = "1x2" if three_way else "moneyline"
        fallback: Optional[Dict[str, float]] = None
        known_market = False
        for key, market in _iter_markets(markets):
            meta = catalog.get(str(key))
            if meta is None:
                continue
            known_market = True
            if not meta.is_full_time or meta.market_type not in _H2H_TYPES:
                continue
            prices = _prices_from_catalog(market, meta)
            if len(prices) != expected:
                continue
            if meta.market_type == preferred:
                return prices
            fallback = fallback or prices
        if fallback is not None:
            return fallback
        if known_market:
            # El catalogo conoce este mercado y no es de ganador: no se adivina.
            return {}

    return parse_match_winner(markets, three_way)


def _parse_h2h(
    bookmakers: Mapping[str, Any],
    three_way: bool,
    catalog: Optional[Catalog] = None,
) -> Dict[str, Dict[str, float]]:
    """{resultado: {casa: cuota}} exigiendo Pinnacle completo."""
    expected = 3 if three_way else 2
    odds: Dict[str, Dict[str, float]] = {}

    reference = bookmakers.get(config.REFERENCE_BOOK)
    if reference is None:
        return {}
    reference_prices = _h2h_prices(reference, three_way, catalog)
    if len(reference_prices) != expected:
        logger.debug(
            "Pinnacle no trae el mercado ganador completo (%d/%d outcomes).",
            len(reference_prices),
            expected,
        )
        return {}
    for outcome, price in reference_prices.items():
        odds.setdefault(outcome, {})[config.REFERENCE_BOOK] = float(price)

    execution = bookmakers.get(config.EXECUTION_BOOK)
    if execution is not None:
        for outcome, price in _h2h_prices(execution, three_way, catalog).items():
            odds.setdefault(outcome, {})[config.EXECUTION_BOOK] = float(price)

    return odds


# ---------------------------------------------------------------------------
# Parseo de /v4/odds: mercados secundarios de 2 vias
# ---------------------------------------------------------------------------
# Linea con decimales ("2.5") o con signo ("-1"). Se evitan los IDs numericos
# sin formato de linea (marketId 501, fixtureId...) y las lineas partidas
# ("-0.5/1"), que no se pueden emparejar de forma fiable.
_LINE_RE = re.compile(r"(?<![\d.])([+-]?\d+\.\d+|[+-]\d+)(?![\d.])")
_SPLIT_LINE_RE = re.compile(r"\d\s*[/,]\s*[+-]?\d")


def _line_from_text(text: Any) -> Optional[float]:
    if not isinstance(text, str):
        return None
    if _SPLIT_LINE_RE.search(text):  # linea asiatica partida -> ambigua
        return None
    match = _LINE_RE.search(text)
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    if not math.isfinite(value) or abs(value) > 10000:
        return None
    return value


def _line_from_specifier(value: Any) -> Optional[float]:
    """Linea dentro de specifiers/metadatos (dict, lista o texto)."""
    if isinstance(value, dict):
        for key, item in value.items():
            normalized_key = _norm(key)
            if any(token in normalized_key for token in ("line", "total", "handicap", "point", "hcp", "spread")):
                if isinstance(item, bool):
                    continue
                if isinstance(item, (int, float)):
                    return float(item)
                if isinstance(item, str):
                    number = _line_from_text(item)
                    if number is not None:
                        return number
        for item in value.values():
            number = _line_from_text(item) if isinstance(item, str) else None
            if number is not None:
                return number
    elif isinstance(value, list):
        for item in value:
            number = _line_from_specifier(item)
            if number is not None:
                return number
    elif isinstance(value, str):
        return _line_from_text(value)
    return None


def _extract_line(
    market: Mapping[str, Any],
    outcomes: List[Tuple[str, Dict[str, Any]]],
    fallback_key: str = "",
) -> Optional[float]:
    """Linea numerica del mercado: campos explicitos, bookmakerMarketId o nombre."""
    # 1) Campos numericos explicitos
    for key in ("line", "lines", "point", "points", "handicap", "handicapValue", "hcp",
                "spread", "total", "totalValue", "lineValue", "marketLine", "value"):
        value = market.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            number = _line_from_text(value)
            if number is not None:
                return number
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, (int, float)) and not isinstance(item, bool):
                    return float(item)
        elif isinstance(value, dict):
            number = _first_number(value, ("line", "points", "point", "handicap", "total", "value"))
            if number is not None:
                return number

    # 2) Especificadores / metadatos del mercado
    for key in ("specifier", "specifiers", "marketParameters", "parameters", "meta", "metadata"):
        number = _line_from_specifier(market.get(key))
        if number is not None:
            return number

    # 3) Texto del mercado (incluye bookmakerMarketId, p.ej. "TOTAL_CORNERS_9.5")
    for key in ("bookmakerMarketId", "bookmaker_market_id", "marketDescription", "description",
                "marketName", "name", "title", "key"):
        value = market.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            continue
        number = _line_from_text(str(value))
        if number is not None:
            return number
    if fallback_key:
        number = _line_from_text(str(fallback_key))
        if number is not None:
            return number

    # 4) Metadatos de los outcomes
    for _, outcome in outcomes:
        for key in ("line", "handicap", "points", "point", "total", "value",
                    "bookmakerOutcomeId", "outcomeId"):
            value = outcome.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                return float(value)
            if isinstance(value, str):
                number = _line_from_text(value)
                if number is not None:
                    return number
    return None


def _is_first_half(text: str) -> bool:
    return any(hint in text for hint in _FIRST_HALF_HINTS)


def _is_second_half(text: str) -> bool:
    return any(hint in text for hint in _SECOND_HALF_HINTS)


def _classify_market(
    market: Mapping[str, Any],
    fallback_key: str,
    is_basketball: bool,
) -> Optional[str]:
    """Familia normalizada del mercado secundario (o None si no aplica)."""
    pieces: List[str] = []
    for key in ("marketName", "market_name", "name", "market", "title", "description",
                "marketDescription", "type", "key", "bookmakerMarketId",
                "bookmaker_market_id", "specifier", "specifiers"):
        value = market.get(key)
        if isinstance(value, str) and value.strip():
            pieces.append(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            pieces.append(str(value))
        elif isinstance(value, dict):
            pieces.extend(str(item) for item in value.values() if isinstance(item, str))
    if fallback_key:
        pieces.append(str(fallback_key))

    text = _norm(" | ".join(pieces))
    if not text or _is_second_half(text):
        return None

    words = set(text.replace("/", " ").replace(".", " ").split())

    if "corner" in text:
        family: Optional[str] = "total_corners_h1" if _is_first_half(text) else "total_corners"
    elif any(token in text for token in ("card", "booking", "amonestacion", "tarjeta", "yellow")):
        family = "total_cards"
    elif any(token in text for token in ("handicap", "spread", "asian", "hcp")):
        family = "spread"
    elif words & {"total", "totals", "over", "under", "o", "u"}:
        family = "total_points" if is_basketball else "total_goals"
    else:
        return None

    # Solo totales del partido: fuera "team total", "home total"...
    if family in _TOTAL_FAMILIES and "team" in words:
        return None
    # Fuera los mercados de 1a parte salvo corners de 1a parte (si, es redundante).
    if _is_first_half(text) and family != "total_corners_h1":
        return None
    return family


def _side_for(
    outcome: Mapping[str, Any],
    family: str,
    home: str,
    away: str,
) -> Optional[str]:
    """OVER/UNDER (totales) o HOME/AWAY (handicaps) de un outcome."""
    name = _outcome_name(outcome)
    if family in _TOTAL_FAMILIES:
        side = _total_side(name)
        if side is not None:
            return side
        return _total_side(_outcome_id(outcome) or "")

    canonical = canonical_outcome(name, home, away)
    if canonical in ("HOME", "AWAY"):
        return canonical
    outcome_id = _outcome_id(outcome)
    if outcome_id in ("1", "HOME"):
        return "HOME"
    if outcome_id in ("2", "AWAY"):
        return "AWAY"
    return None


def _secondary_entry(
    market: Mapping[str, Any],
    key: str,
    is_basketball: bool,
    home: str,
    away: str,
    catalog: Optional[Catalog],
) -> Optional[Tuple[str, float, Dict[str, float]]]:
    """(familia, linea, {lado: cuota}) de un mercado secundario, o None."""
    meta = catalog.get(str(key)) if catalog else None

    if meta is not None:
        family = _family_from_meta(meta, is_basketball)
        if family is None or family == "h2h":
            return None
        line = meta.line
        if line is None or not math.isfinite(float(line)):
            logger.debug("Mercado %s del catalogo sin linea; se ignora.", meta.name)
            return None
        if market.get("marketActive") is False:
            logger.debug("Mercado %s suspendido por la casa; se ignora.", meta.name)
            return None
        sides = _prices_from_catalog(market, meta)
        expected_sides = {"OVER", "UNDER"} if family in _TOTAL_FAMILIES else {"HOME", "AWAY"}
        if set(sides) != expected_sides:
            logger.debug(
                "Mercado %s (%s): lados %s incompletos; se ignora.",
                meta.name, family, sorted(sides),
            )
            return None
        return family, round(float(line), 3), sides

    # Sin catalogo: heuristica por nombres/ids del payload.
    outcomes = _collect_outcomes(market)
    if len(outcomes) != 2:  # los secundarios soportados son de 2 vias
        return None

    family = _classify_market(market, key, is_basketball)
    if family is None or family == "h2h":
        return None

    line = _extract_line(market, outcomes, key)
    if line is None:
        logger.debug("Mercado %s sin linea numerica; se ignora.", _market_name(market, key))
        return None

    sides: Dict[str, float] = {}
    for _, outcome in outcomes:
        price = _price_from_outcome(outcome)
        side = _side_for(outcome, family, home, away)
        if price is None or side is None or side in sides:
            return None
        sides[side] = price

    expected_sides = {"OVER", "UNDER"} if family in _TOTAL_FAMILIES else {"HOME", "AWAY"}
    if set(sides) != expected_sides:
        logger.debug(
            "Mercado %s (%s) con lados %s no esperados; se ignora.",
            _market_name(market, key), family, sorted(sides),
        )
        return None
    return family, round(float(line), 3), sides


def _book_secondary_index(
    markets: Any,
    is_basketball: bool,
    home: str,
    away: str,
    catalog: Optional[Catalog] = None,
) -> Dict[str, Dict[float, Dict[str, float]]]:
    """{familia: {linea: {lado: cuota}}} de un bookmaker."""
    index: Dict[str, Dict[float, Dict[str, float]]] = {}

    for key, market in _iter_markets(markets):
        entry = _secondary_entry(market, key, is_basketball, home, away, catalog)
        if entry is None:
            continue
        family, line_key, sides = entry
        family_slot = index.setdefault(family, {})
        if line_key in family_slot:  # linea duplicada: nos quedamos con la primera
            continue
        family_slot[line_key] = sides

    return index


def parse_secondary_markets(
    bookmakers: Mapping[str, Any],
    is_basketball: bool,
    home: str,
    away: str,
    catalog: Optional[Catalog] = None,
) -> Dict[str, Dict[str, Dict[str, float]]]:
    """Empareja mercados secundarios por familia + linea exacta entre las 2 casas.

    Solo devuelve una linea si Pinnacle y 1xBet tienen la misma linea numerica y
    los dos resultados completos en ambas casas (requisito para el devigging).
    """
    reference_value = bookmakers.get(config.REFERENCE_BOOK)
    execution_value = bookmakers.get(config.EXECUTION_BOOK)
    if reference_value is None or execution_value is None:
        return {}
    if not _book_available(reference_value) or not _book_available(execution_value):
        logger.debug("Alguna casa esta suspendida; no se evaluan secundarios.")
        return {}

    reference = _book_secondary_index(
        _markets_of(reference_value), is_basketball, home, away, catalog
    )
    execution = _book_secondary_index(
        _markets_of(execution_value), is_basketball, home, away, catalog
    )

    combined: Dict[str, Dict[str, Dict[str, float]]] = {}
    for family, lines in reference.items():
        execution_lines = execution.get(family) or {}
        for line, reference_sides in lines.items():
            execution_sides = execution_lines.get(line)
            if not execution_sides:
                logger.debug("Linea %s %s solo existe en Pinnacle; se ignora.", family, line)
                continue
            if set(reference_sides) != set(execution_sides):
                logger.debug("Linea %s %s con lados distintos entre casas; se ignora.", family, line)
                continue

            market_key = f"{family}:{line:g}"
            for side, price in reference_sides.items():
                combined.setdefault(market_key, {}).setdefault(side, {})[
                    config.REFERENCE_BOOK
                ] = float(price)
                combined[market_key][side][config.EXECUTION_BOOK] = float(execution_sides[side])

    return combined


def parse_fixture_odds(
    payload: Any,
    fixture: Fixture,
    sport_label: str,
    three_way: bool,
    catalog: Optional[Catalog] = None,
) -> Optional[EventOdds]:
    """Convierte la respuesta de /v4/odds en un EventOdds normalizado."""
    bookmakers = _bookmaker_odds_map(payload)
    if not bookmakers:
        return None

    odds: Dict[str, Dict[str, Dict[str, float]]] = {}

    h2h = _parse_h2h(bookmakers, three_way, catalog)
    if h2h:
        odds["h2h"] = h2h

    if config.SECONDARY_MARKETS_ENABLED:
        normalized_label = _norm(sport_label)
        is_basketball = "balonc" in normalized_label or "basket" in normalized_label
        odds.update(
            parse_secondary_markets(
                bookmakers, is_basketball, fixture.home, fixture.away, catalog
            )
        )

    if not odds:
        return None

    return EventOdds(
        sport=sport_label,
        league=fixture.league,
        home=fixture.home,
        away=fixture.away,
        # UTC de OddsPapi -> "YYYY-MM-DD HH:MM ART" (hora de Argentina).
        start_time=fixture.start_time_local,
        odds=odds,
        event_id=fixture.fixture_id,
        start_time_utc=str(fixture.start_time or ""),
    )


# ---------------------------------------------------------------------------
# Presupuesto de peticiones (persistente)
# ---------------------------------------------------------------------------
class RequestBudget:
    """Contador de peticiones con rollover diario y mensual."""

    def __init__(
        self,
        path: str | Path = config.API_USAGE_PATH,
        daily_limit: int = config.DAILY_REQUEST_LIMIT,
        monthly_limit: int = config.MONTHLY_REQUEST_LIMIT,
    ) -> None:
        self.path = Path(path)
        self.daily_limit = max(0, int(daily_limit))
        self.monthly_limit = max(0, int(monthly_limit))
        self.data = self._load()

    # -- internos -----------------------------------------------------------
    @staticmethod
    def _today() -> str:
        """Dia LOCAL del bot (Argentina, UTC-3): el reinicio es a medianoche local."""
        return timeutil.day_key()
    @staticmethod
    def _month() -> str:
        """Mes LOCAL del bot (Argentina, UTC-3)."""
        return timeutil.month_key()

    def _defaults(self) -> Dict[str, Any]:
        return {
            "date": self._today(),
            "month": self._month(),
            "requests_today": 0,
            "requests_month": 0,
            "total": 0,
            "last_request": None,
            "history": {},
        }

    def _load(self) -> Dict[str, Any]:
        data = self._defaults()
        raw = state_store.load_json("odds_usage", self.path, data)
        if not isinstance(raw, dict):
            return data
        data.update({k: raw.get(k, data[k]) for k in data})

        if data.get("date") != self._today():
            data["date"] = self._today()
            data["requests_today"] = 0
        if data.get("month") != self._month():
            data["month"] = self._month()
            data["requests_month"] = 0

        data["requests_today"] = int(data.get("requests_today") or 0)
        data["requests_month"] = int(data.get("requests_month") or 0)
        data["total"] = int(data.get("total") or 0)
        if not isinstance(data.get("history"), dict):
            data["history"] = {}
        return data

    def _save(self) -> None:
        state_store.save_json("odds_usage", self.path, self.data)

    # -- API publica --------------------------------------------------------
    @property
    def used_today(self) -> int:
        return int(self.data["requests_today"])

    @property
    def used_month(self) -> int:
        return int(self.data["requests_month"])

    @property
    def remaining_today(self) -> int:
        return max(0, self.daily_limit - self.used_today)

    @property
    def remaining_month(self) -> int:
        return max(0, self.monthly_limit - self.used_month)

    def status(self) -> Dict[str, Any]:
        return {
            "fecha": self.data["date"],
            "peticiones_hoy": self.used_today,
            "limite_diario": self.daily_limit,
            "restantes_hoy": self.remaining_today,
            "peticiones_mes": self.used_month,
            "limite_mensual": self.monthly_limit,
            "restantes_mes": self.remaining_month,
            "total_historico": int(self.data.get("total") or 0),
            "ultima_peticion": self.data.get("last_request"),
        }

    def check(self) -> None:
        """Lanza BudgetExceeded si ya no queda presupuesto."""
        if self.remaining_month <= 0:
            raise BudgetExceeded(
                f"Limite mensual alcanzado ({self.used_month}/{self.monthly_limit}). "
                "Espera al proximo mes para seguir consultando la API."
            )
        if self.remaining_today <= 0:
            raise BudgetExceeded(
                f"Limite diario alcanzado ({self.used_today}/{self.daily_limit}). "
                "El bot se detiene para no gastar el plan gratuito."
            )

    def register(self) -> None:
        """Registra una peticion consumida.

        Se llama cuando OddsPapi devuelve una respuesta HTTP real (200, 4xx,
        5xx), no antes: si el intento muere por DNS, conexion o timeout la
        peticion no llega al servidor y no debe gastar plan.
        """
        self.data["requests_today"] = self.used_today + 1
        self.data["requests_month"] = self.used_month + 1
        self.data["total"] = int(self.data.get("total") or 0) + 1
        self.data["last_request"] = timeutil.local_stamp()
        history = self.data.setdefault("history", {})
        history[self._today()] = self.used_today
        self._save()


# ---------------------------------------------------------------------------
# Parser legacy (compatibilidad con formatos antiguos y datos de demo viejos)
# ---------------------------------------------------------------------------
_LEGACY_TIME_KEYS = ("commence_time", "commenceTime", "start_time", "startTime", "starts_at",
                     "startDate", "start_date", "date", "kickoff", "time")
_LEGACY_ID_KEYS = ("id", "event_id", "eventId", "fixture_id", "key")
_LEGACY_HOME_KEYS = ("home_team", "homeTeam", "home", "team_home", "teamHome", "local", "localteam")
_LEGACY_AWAY_KEYS = ("away_team", "awayTeam", "away", "team_away", "teamAway", "visitante", "awayteam")
_PRICE_KEYS = ("price", "odds", "decimal", "value", "odd", "decimal_odds", "decimalOdds")


def _parse_outcomes(raw: Any, home: str, away: str) -> Dict[str, float]:
    prices: Dict[str, float] = {}
    items: List[Tuple[Any, Any]] = []

    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                name = _first(item, ("name", "label", "outcome", "type", "selection", "title"))
                items.append((name, item))

    for name, value in items:
        if isinstance(value, dict):
            price = _first_number(value, _PRICE_KEYS)
        else:
            price = _first_number({"v": value}, ("v",))
        if price is None or price <= 1.0:
            continue
        outcome = canonical_outcome(name, home, away)
        if outcome is None:
            continue
        prices[outcome] = max(prices.get(outcome, 0.0), price)

    return prices


def _parse_markets(raw: Any, home: str, away: str) -> Dict[str, Dict[str, float]]:
    markets: Dict[str, Dict[str, float]] = {}
    items: List[Tuple[Any, Any]] = []

    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                name = _first(item, ("key", "name", "market", "type", "label"))
                items.append((name, item))

    for name, value in items:
        market_key = canonical_market(name)
        if market_key is None:
            continue

        if isinstance(value, dict):
            line = _first(value, ("line", "point", "handicap", "spread"))
            if line not in (None, "", 0, 0.0, "0", "0.0"):
                continue  # mercado con linea en el parser legacy: se ignora
            outcomes_raw = _first(value, ("outcomes", "selections", "prices", "odds", "options"))
            if outcomes_raw is None:
                outcomes_raw = value
        else:
            outcomes_raw = value

        prices = _parse_outcomes(outcomes_raw, home, away)
        if len(prices) >= 2:
            markets.setdefault(market_key, {}).update(prices)

    return markets


def _parse_bookmakers(raw: Any, home: str, away: str) -> Dict[str, Dict[str, Dict[str, float]]]:
    odds: Dict[str, Dict[str, Dict[str, float]]] = {}
    items: List[Tuple[Any, Any]] = []

    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                name = _first(item, ("key", "slug", "name", "bookmaker", "bookmaker_key", "title", "id"))
                items.append((name, item))

    for name, value in items:
        if not name:
            continue
        book_key = normalize_book_name(name)
        if not book_key:
            continue
        markets_raw: Any = value
        if isinstance(value, dict):
            nested = _first(value, ("markets", "bets", "odds", "prices"))
            if nested is not None:
                markets_raw = nested
        markets = _parse_markets(markets_raw, home, away)
        for market_key, prices in markets.items():
            outcomes = odds.setdefault(market_key, {})
            for outcome, price in prices.items():
                books = outcomes.setdefault(outcome, {})
                books[book_key] = max(books.get(book_key, 0.0), float(price))

    return odds


def _split_match_name(label: str) -> Tuple[str, str]:
    for sep in (" vs ", " v ", " - ", " @ ", " versus ", " / "):
        if sep in label:
            home, away = label.split(sep, 1)
            return home.strip(), away.strip()
    return "", ""


def parse_event(raw: Any, sport_label: str) -> Optional[EventOdds]:
    """Parser legacy de un evento con estructura de bookmakers antigua."""
    if not isinstance(raw, dict):
        return None

    teams = raw.get("teams") if isinstance(raw.get("teams"), dict) else {}
    home = _first(raw, _LEGACY_HOME_KEYS) or teams.get("home") or teams.get("homeTeam")
    away = _first(raw, _LEGACY_AWAY_KEYS) or teams.get("away") or teams.get("awayTeam")

    if (not home or not away) and isinstance(raw.get("participants"), list):
        names = [p.get("name") for p in raw["participants"] if isinstance(p, dict) and p.get("name")]
        if len(names) >= 2:
            home, away = names[0], names[1]

    if not home or not away:
        label = _first(raw, ("name", "title", "match", "fixture", "description"), "")
        if isinstance(label, str) and label:
            parsed_home, parsed_away = _split_match_name(label)
            home, away = home or parsed_home, away or parsed_away

    if not home or not away:
        return None

    league = ""
    for key in ("league", "competition", "tournament", "category", "group"):
        value = raw.get(key)
        if isinstance(value, dict):
            league = str(_first(value, ("name", "title", "key"), "") or "")
        elif isinstance(value, str):
            league = value
        if league:
            break

    start_time = str(_first(raw, _LEGACY_TIME_KEYS, "") or "")
    event_id = str(_first(raw, _LEGACY_ID_KEYS, "") or "")

    books_raw = _first(raw, ("bookmakers", "books", "bookmaker_odds"))
    if books_raw is None:
        candidate = raw.get("odds")
        if isinstance(candidate, dict) and candidate and all(
            isinstance(v, (dict, list)) for v in candidate.values()
        ):
            books_raw = candidate

    odds = _parse_bookmakers(books_raw, str(home), str(away))
    if not odds:
        return None

    return EventOdds(
        sport=sport_label,
        league=league,
        home=str(home).strip(),
        away=str(away).strip(),
        start_time=timeutil.format_kickoff(start_time),
        odds=odds,
        event_id=event_id,
        start_time_utc=str(start_time or ""),
    )


def parse_events(payload: Any, sport_label: str) -> List[EventOdds]:
    """Parser legacy de listas de eventos (compatibilidad)."""
    events: List[EventOdds] = []
    for raw in _find_event_list(payload):
        try:
            event = parse_event(raw, sport_label)
        except Exception as exc:
            logger.debug("Evento descartado por error de parseo: %s", exc)
            continue
        if event is not None:
            events.append(event)
    return events


# ---------------------------------------------------------------------------
# Cliente OddsPapi v4
# ---------------------------------------------------------------------------
# Fallos que no llegan a salir del equipo (DNS, Wi-Fi desconectada al despertar
# la Mac, timeout): no consumen presupuesto. Los de red local (ConnectionError)
# esperan LOCAL_NETWORK_RETRY_DELAY antes de cada reintento, con tope de
# LOCAL_NETWORK_MAX_ATTEMPTS intentos, para dar tiempo a macOS a reconectar en
# vez de quemar los intentos en vano.
LOCAL_NETWORK_RETRY_DELAY = 15.0
LOCAL_NETWORK_MAX_ATTEMPTS = 3


def _describe_network_error(exc: BaseException) -> str:
    """Motivo corto del fallo de red (la cadena de urllib3 es enorme).

    De "Max retries exceeded ... (Caused by NameResolutionError(...))" se queda
    con la causa final, que es la que dice si fue DNS, conexion rechazada, etc.
    """
    text = " ".join(str(exc).split())
    if "Caused by " in text:
        text = text.split("Caused by ", 1)[1].rstrip(")")
    text = text or type(exc).__name__
    return text if len(text) <= 180 else f"{text[:177]}..."


class OddsPapiClient:
    """Cliente HTTP de OddsPapi v4 con reintentos, pausa preventiva antes de
    cada consulta de cuotas y control de presupuesto."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        fixtures_path: Optional[str] = None,
        odds_path: Optional[str] = None,
        auth_mode: Optional[str] = None,
        timeout: Optional[int] = None,
        window_hours: Optional[int] = None,
        budget: Optional[RequestBudget] = None,
        extra_params: Optional[Mapping[str, Any]] = None,
        session: Optional[requests.Session] = None,
        max_odds_calls: Optional[int] = None,
        odds_pause: Optional[float] = None,
    ) -> None:
        self.api_key = (api_key if api_key is not None else config.ODDSPAPI_API_KEY) or ""
        self.base_url = (base_url or config.ODDSPAPI_BASE_URL).rstrip("/")
        self.fixtures_path = fixtures_path or config.ODDSPAPI_FIXTURES_PATH
        self.odds_path = odds_path or config.ODDSPAPI_ODDS_PATH
        self.auth_mode = (auth_mode or config.ODDSPAPI_AUTH_MODE).lower()
        self.timeout = int(timeout or config.REQUEST_TIMEOUT)
        self.window_hours = int(window_hours or config.ODDSPAPI_WINDOW_HOURS)
        self.budget = budget or RequestBudget()
        # Una instancia = una ejecucion del bot: este contador reparte el
        # presupuesto diario entre las rondas (no se puede pedir mas de
        # MAX_ODDS_CALLS_PER_RUN cuotas por corrida, sumando todos los deportes).
        self.max_odds_calls = (
            config.MAX_ODDS_CALLS_PER_RUN
            if max_odds_calls is None
            else max(0, int(max_odds_calls))
        )
        self.odds_calls = 0
        # Pausa preventiva antes de cada /v4/odds. Pedir cuotas inmediatamente
        # despues de /v4/fixtures provoca 429 en el plan gratuito; el reintento
        # de ese 429 gastaria peticiones extra del presupuesto diario.
        self.odds_pause = (
            config.ODDS_PAUSE_SECONDS
            if odds_pause is None
            else max(0.0, float(odds_pause))
        )
        self.session = session or requests.Session()
        if hasattr(self.session, "headers"):
            self.session.headers.update(
                {
                    "Accept": "application/json",
                    "User-Agent": "bot-1xbet-ev/2.0 (+python-requests)",
                }
            )
        self.extra_params: Dict[str, Any] = dict(extra_params or self._load_extra_params())

    # -- configuracion ------------------------------------------------------
    @staticmethod
    def _load_extra_params() -> Dict[str, Any]:
        raw = config.ODDSPAPI_EXTRA_PARAMS.strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError as exc:
            logger.warning("ODDSPAPI_EXTRA_PARAMS no es JSON valido (%s); se ignora.", exc)
            return {}

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @staticmethod
    def _sport(sport_key: str) -> Dict[str, Any]:
        sport_cfg = config.SPORTS.get(sport_key)
        if not sport_cfg:
            raise OddsPapiError(f"Deporte desconocido: {sport_key}")
        return sport_cfg

    def _headers(self) -> Dict[str, str]:
        # v4 usa ?apiKey=... en la query; las cabeceras son opcionales.
        if self.auth_mode != "header" or not self.api_key:
            return {}
        return {
            "Authorization": f"Bearer {self.api_key}",
            "X-API-Key": self.api_key,
        }

    def _params(self, **required: Any) -> Dict[str, Any]:
        """Parametros de query: extra + apiKey + los obligatorios (estos mandan)."""
        params: Dict[str, Any] = dict(self.extra_params)
        if self.api_key:
            params["apiKey"] = self.api_key
        params.update({key: value for key, value in required.items() if value is not None})
        return params

    # -- HTTP ---------------------------------------------------------------
    def _request(self, path: str, params: Mapping[str, Any]) -> Any:
        """GET con reintentos y presupuesto que solo cuenta respuestas reales.

        ``budget.register()`` se llama DESPUES de obtener la respuesta: si el
        intento falla antes de que OddsPapi conteste (DNS, Wi-Fi caida al salir
        del reposo, timeout de conexion) la peticion no llego a salir y no debe
        gastar plan. Los fallos de red local esperan ``LOCAL_NETWORK_RETRY_DELAY``
        segundos antes de reintentar, con un tope de ``LOCAL_NETWORK_MAX_ATTEMPTS``
        intentos (3 con la configuracion por defecto).
        """
        url = f"{self.base_url}{path}"
        attempts = config.MAX_RETRIES + 1  # 3 con MAX_RETRIES=2 (valor por defecto)
        last_error: Optional[Exception] = None

        for attempt in range(attempts):
            self.budget.check()  # no gasta: solo valida el tope antes de salir
            try:
                response = self.session.get(
                    url, params=dict(params), headers=self._headers(), timeout=self.timeout
                )
            except requests.exceptions.ConnectionError as exc:
                # DNS (NameResolutionError), NewConnectionError, Wi-Fi caida...
                # Ninguna de estas llega al servidor: presupuesto intacto.
                last_error = exc
                logger.warning(
                    "Sin conexion con OddsPapi en %s (intento %d/%d): %s",
                    url,
                    attempt + 1,
                    attempts,
                    _describe_network_error(exc),
                )
                if attempt + 1 >= min(attempts, LOCAL_NETWORK_MAX_ATTEMPTS):
                    break
                logger.info(
                    "Reintentando en %.0fs para que macOS recupere la conexion...",
                    LOCAL_NETWORK_RETRY_DELAY,
                )
                time.sleep(LOCAL_NETWORK_RETRY_DELAY)
                continue
            except requests.exceptions.Timeout as exc:
                # Tampoco hubo respuesta HTTP: el servidor no contesta (o ni
                # siquiera se establecio la conexion). No se descuenta nada.
                last_error = exc
                logger.warning("Timeout en %s (intento %d/%d)", url, attempt + 1, attempts)
                if attempt + 1 >= attempts:
                    break
                time.sleep(config.RETRY_BACKOFF * (2 ** attempt))
                continue
            except requests.exceptions.RequestException as exc:
                # Errores raros de requests (URL invalida, redirects, SSL...).
                last_error = exc
                logger.warning(
                    "Error de red en %s (intento %d/%d): %s",
                    url,
                    attempt + 1,
                    attempts,
                    _describe_network_error(exc),
                )
                if attempt + 1 >= attempts:
                    break
                time.sleep(config.RETRY_BACKOFF * (2 ** attempt))
                continue

            # --- A partir de aqui OddsPapi respondio: es una peticion real ---
            self.budget.register()

            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError as exc:
                    raise OddsPapiError(
                        f"Respuesta no JSON de OddsPapi: {response.text[:200]}"
                    ) from exc

            if response.status_code in (401, 403):
                body = response.text or ""
                # 403 por fixture en vivo / mercado restringido: no es un
                # problema de credenciales, el escaneo debe continuar.
                if response.status_code == 403 and "RESTRICTED_ACCESS" in body.upper():
                    raise OddsPapiError(
                        "OddsPapi restringio el acceso a este partido "
                        "(en vivo o mercado no incluido en tu plan)."
                    )
                raise AuthError(
                    f"OddsPapi rechazo la API key (HTTP {response.status_code}). "
                    "Revisa ODDSPAPI_API_KEY y tu plan."
                )

            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                wait = float(retry_after) if str(retry_after).isdigit() else 60.0
                last_error = OddsPapiError(f"Rate limit (429); espera sugerida {wait:.0f}s")
                if attempt + 1 < attempts:
                    logger.warning("Rate limit 429 en OddsPapi; esperando %.0fs", wait)
                    time.sleep(min(wait, 90.0))
                    continue
                break

            if 500 <= response.status_code < 600:
                last_error = OddsPapiError(f"HTTP {response.status_code} en OddsPapi")
                if attempt + 1 < attempts:
                    time.sleep(config.RETRY_BACKOFF * (2 ** attempt))
                    continue
                break

            # 4xx que no son de auth ni rate limit (404 sin cuotas, 400...).
            raise OddsPapiError(
                f"HTTP {response.status_code} en OddsPapi: {response.text[:200]}"
            )

        raise OddsPapiError(f"No se pudo consultar OddsPapi: {last_error}")

    # -- API publica --------------------------------------------------------
    @staticmethod
    def _sport_ids() -> List[int]:
        ids: List[int] = []
        for value in config.SPORTS.values():
            try:
                ids.append(int(value.get("sportId")))
            except (TypeError, ValueError):
                continue
        return ids

    def get_market_catalog(self, force: bool = False) -> Dict[str, MarketMeta]:
        """{marketId: MarketMeta} desde cache local o /v4/markets (1 peticion).

        La cache dura ``MARKETS_CACHE_TTL_DAYS`` dias, asi que en regimen normal
        no gasta peticiones. Si la descarga falla se devuelve {} y el parser
        recurre a la heuristica por nombres.
        """
        if not config.USE_MARKET_CATALOG:
            return {}
        sport_ids = self._sport_ids()

        if not force:
            catalog = load_catalog(
                config.MARKETS_CACHE_PATH, config.MARKETS_CACHE_TTL_DAYS, sport_ids
            )
            if catalog:
                logger.debug("Catalogo de mercados desde cache: %d mercados.", len(catalog))
                return catalog

        if self.budget.remaining_today <= 0:
            logger.warning(
                "Sin peticiones para descargar /v4/markets; se usara la heuristica."
            )
            return {}

        try:
            payload = self._request(config.ODDSPAPI_MARKETS_PATH, self._params())
        except (AuthError, OddsPapiError) as exc:
            logger.warning("No se pudo descargar /v4/markets (%s); heuristica activa.", exc)
            return {}

        catalog = catalog_from_payload(payload, sport_ids)
        if not catalog:
            logger.warning("Catalogo de mercados vacio o con formato inesperado.")
            return {}

        try:
            save_catalog(config.MARKETS_CACHE_PATH, catalog, sport_ids)
        except OSError as exc:
            logger.warning("No se pudo guardar el catalogo de mercados: %s", exc)
        logger.info("Catalogo de mercados actualizado: %d mercados.", len(catalog))
        return catalog

    def get_fixtures(
        self,
        sport_key: str,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> List[Fixture]:
        """GET /v4/fixtures para un deporte (1 peticion)."""
        if not self.configured:
            raise AuthError("ODDSPAPI_API_KEY vacia: configura el archivo .env")

        sport_cfg = self._sport(sport_key)
        start_dt = start or datetime.now(timezone.utc)
        end_dt = end or (start_dt + timedelta(hours=self.window_hours))

        params = self._params(
            sportId=sport_cfg["sportId"],
            **{"from": _iso_utc(start_dt), "to": _iso_utc(end_dt)},
        )
        payload = self._request(self.fixtures_path, params)
        fixtures = parse_fixtures(payload)
        pregame = sum(1 for fixture in fixtures if fixture.is_pregame)
        logger.info(
            "Fixtures %s (sportId=%s): %d recibidos, %d Pre-Game con cuotas",
            sport_cfg["label"],
            sport_cfg["sportId"],
            len(fixtures),
            pregame,
        )
        return fixtures

    def get_fixture_odds(
        self, fixture: Fixture, sport_key: str, catalog: Optional[Catalog] = None
    ) -> Optional[EventOdds]:
        """GET /v4/odds para un fixture concreto (1 peticion)."""
        if self.odds_calls >= self.max_odds_calls:
            raise BudgetExceeded(
                f"Tope de {self.max_odds_calls} consultas de cuotas por ejecucion "
                "alcanzado (MAX_ODDS_CALLS_PER_RUN): el resto se reparte en la "
                "proxima ronda."
            )
        if self.budget.remaining_today <= 0:
            raise BudgetExceeded("Sin peticiones disponibles hoy para pedir cuotas.")

        # Pausa preventiva: justo despues de /v4/fixtures OddsPapi responde 429,
        # y el reintento de ese 429 gastaria peticiones extra del plan diario.
        if self.odds_pause > 0:
            logger.debug(
                "Pausa preventiva de %.1fs antes de %s",
                self.odds_pause,
                self.odds_path,
            )
            time.sleep(self.odds_pause)

        sport_cfg = self._sport(sport_key)
        self.odds_calls += 1  # cuenta el intento, aunque la red lo tumbe
        payload = self._request(
            self.odds_path,
            self._params(
                fixtureId=fixture.fixture_id,
                bookmakers=config.ODDSPAPI_BOOKMAKERS,
            ),
        )
        return parse_fixture_odds(
            payload,
            fixture,
            sport_cfg["label"],
            bool(sport_cfg.get("three_way", True)),
            catalog,
        )

    def get_usable_events(
        self,
        sport_key: str,
        market: Optional[str] = None,
        max_fixtures: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> List[EventOdds]:
        """Fixtures Pre-Game + cuotas de Pinnacle y 1xBet (h2h y secundarios).

        Gasta 1 peticion de fixtures + 1 por cada fixture consultado, sin superar
        nunca ``budget.remaining_today`` ni ``max_fixtures``. Los mercados
        secundarios vienen en la misma respuesta de /v4/odds: coste cero.

        Antes de gastar una consulta de cuotas se descarta cualquier fixture
        cuyo inicio UTC sea <= ahora + 5 minutos o sea un placeholder
        ``00:00:00 UTC`` sin hora real.
        """
        sport_cfg = self._sport(sport_key)
        fixtures = self.get_fixtures(sport_key)
        now_utc = now or datetime.now(timezone.utc)
        pregame: List[Fixture] = []
        for fixture in sorted(fixtures, key=lambda item: item.start_time or "9999"):
            if not fixture.is_pregame:
                continue
            if not starts_after_cutoff(fixture.start_time, now_utc):
                logger.info(
                    "Descartado %s (fixture %s): inicio %s <= ahora+%d min "
                    "o 00:00 UTC sin confirmar.",
                    fixture.label,
                    fixture.fixture_id,
                    fixture.start_time,
                    PREGAME_MARGIN_MINUTES,
                )
                continue
            pregame.append(fixture)

        # Catalogo de mercados: 1 peticion la primera vez del periodo, luego
        # cache local. Permite clasificar por marketType/period y leer la linea
        # exacta (campo handicap) sin heurísticas.
        catalog = self.get_market_catalog()

        limit = (
            config.MAX_FIXTURES_PER_SPORT
            if max_fixtures is None
            else max(0, int(max_fixtures))
        )

        events: List[EventOdds] = []
        attempts = 0

        for fixture in pregame:
            if attempts >= limit:
                logger.info(
                    "Tope de %d fixtures por deporte alcanzado (%d sin consultar).",
                    limit,
                    len(pregame) - attempts,
                )
                break
            if self.odds_calls >= self.max_odds_calls:
                logger.info(
                    "Tope de %d consultas de cuotas por ejecucion alcanzado "
                    "(MAX_ODDS_CALLS_PER_RUN): %d fixtures pasan a la proxima ronda.",
                    self.max_odds_calls,
                    len(pregame) - attempts,
                )
                break
            if self.budget.remaining_today <= 0:
                logger.warning(
                    "Presupuesto diario agotado: %d fixtures se quedan sin consultar.",
                    len(pregame) - attempts,
                )
                break

            attempts += 1
            try:
                event = self.get_fixture_odds(fixture, sport_key, catalog)
            except BudgetExceeded:
                logger.warning("Presupuesto agotado escaneando %s.", sport_cfg["label"])
                break
            except AuthError:
                raise
            except OddsPapiError as exc:
                logger.warning(
                    "Cuotas no disponibles para %s (fixture %s): %s",
                    fixture.label,
                    fixture.fixture_id,
                    exc,
                )
                continue

            if event is None:
                logger.debug("Sin mercados validos en %s", fixture.label)
                continue

            if market:
                usable = event.has_both_books(market)
            else:
                usable = event.has_any_market()

            if usable:
                events.append(event)
            else:
                logger.info("Descartado %s: faltan cuotas en Pinnacle o 1xBet", fixture.label)

        logger.info(
            "%s (sportId=%s): %d eventos utilizables de %d fixtures Pre-Game "
            "(%d consultas de cuotas, %d peticiones restantes hoy)",
            sport_cfg["label"],
            sport_cfg["sportId"],
            len(events),
            len(pregame),
            attempts,
            self.budget.remaining_today,
        )
        return events

    def usage(self) -> Dict[str, Any]:
        """Presupuesto persistido + consumo de cuotas de esta ejecucion."""
        data: Dict[str, Any] = dict(self.budget.status())
        data["cuotas_corrida"] = self.odds_calls
        data["tope_cuotas_corrida"] = self.max_odds_calls
        return data


# ---------------------------------------------------------------------------
# Autotest:  python3 oddspapi_client.py
# ---------------------------------------------------------------------------
def _mk_outcome(
    outcome_id: Any,
    price: float,
    name: Optional[str] = None,
    active: bool = True,
) -> Dict[str, Any]:
    outcome: Dict[str, Any] = {
        "bookmakerOutcomeId": outcome_id,
        "active": active,
        "players": {"0": {"price": price, "active": True}},
    }
    if name:
        outcome["name"] = name
    return outcome


def _mk_market(
    market_id: Any,
    name: str,
    outcomes: List[Dict[str, Any]],
    line: Optional[float] = None,
) -> Dict[str, Any]:
    market: Dict[str, Any] = {"marketId": market_id, "marketName": name, "outcomes": outcomes}
    if line is not None:
        market["line"] = line
    return market


_V4_FIXTURES = {
    "data": [
        {
            "fixtureId": 9001,
            "sportId": 10,
            "participant1Name": "Arsenal",
            "participant2Name": "Chelsea",
            "hasOdds": True,
            "statusName": "Pre-Game",
            "startTime": "2025-06-01T20:00:00Z",
            "leagueName": "Premier League",
        },
        {
            "fixtureId": 9002,
            "sportId": 10,
            "participant1Name": "Inter",
            "participant2Name": "Milan",
            "hasOdds": False,
            "statusName": "Pre-Game",
            "startTime": "2025-06-01T18:00:00Z",
        },
        {
            "fixtureId": 9003,
            "sportId": 10,
            "participant1Name": "PSG",
            "participant2Name": "Lyon",
            "hasOdds": True,
            "statusName": "Live",
            "startTime": "2025-06-01T17:00:00Z",
        },
        {
            "fixtureId": 9004,
            "sportId": 10,
            "participant1Name": "Bayern Munich",
            "participant2Name": "Borussia Dortmund",
            "hasOdds": True,
            "statusName": "Pre-Game",
            "startTime": "2025-06-02T19:30:00Z",
            "leagueName": "Bundesliga",
        },
    ]
}

# Pinnacle: h2h + totales 2.5 y 3.5 + corners + tarjetas + handicap -1.5.
# El 3.5 solo lo cotiza Pinnacle: no debe emparejarse.
_V4_ODDS_FUTBOL = {
    "data": {
        "fixtureId": 9001,
        "bookmakerOdds": {
            "pinnacle": {
                "bookmakerId": 3,
                "markets": [
                    _mk_market(501, "Total Goals", [
                        _mk_outcome("O", 1.95, name="Over"),
                        _mk_outcome("U", 1.90, name="Under"),
                    ], line=2.5),
                    _mk_market(502, "Total Goals", [
                        _mk_outcome("O", 2.10, name="Over"),
                        _mk_outcome("U", 1.75, name="Under"),
                    ], line=3.5),
                    _mk_market(510, "Total Corners", [
                        _mk_outcome("O", 1.90, name="Over"),
                        _mk_outcome("U", 1.90, name="Under"),
                    ], line=9.5),
                    _mk_market(511, "Total Corners 2nd Half", [
                        _mk_outcome("O", 1.95, name="Over"),
                        _mk_outcome("U", 1.85, name="Under"),
                    ], line=5.5),
                    _mk_market(520, "Total Cards", [
                        _mk_outcome("O", 2.10, name="Over"),
                        _mk_outcome("U", 1.70, name="Under"),
                    ], line=4.5),
                    _mk_market(530, "Asian Handicap", [
                        _mk_outcome("1", 2.30, name="Arsenal"),
                        _mk_outcome("2", 1.60, name="Chelsea"),
                    ], line=-1.5),
                    _mk_market(540, "Team Total Goals", [
                        _mk_outcome("O", 1.70, name="Over"),
                        _mk_outcome("U", 2.05, name="Under"),
                    ], line=1.5),
                    _mk_market(502, "Double Chance", [
                        _mk_outcome("1X", 1.30),
                        _mk_outcome("12", 1.40),
                        _mk_outcome("X2", 1.60),
                    ]),
                    _mk_market(101, "1X2", [
                        _mk_outcome("1", 2.00),
                        _mk_outcome("X", 3.50),
                        _mk_outcome("2", 4.20),
                    ]),
                ],
            },
            "1xbet": {
                "bookmakerId": 14,
                "markets": [
                    _mk_market(501, "Total Goals", [
                        _mk_outcome("O", 2.10, name="Over"),
                        _mk_outcome("U", 1.80, name="Under"),
                    ], line=2.5),
                    _mk_market(510, "Total Corners", [
                        _mk_outcome("O", 2.08, name="Over"),
                        _mk_outcome("U", 1.78, name="Under"),
                    ], line=9.5),
                    _mk_market(520, "Total Cards", [
                        _mk_outcome("O", 1.85, name="Over"),
                        _mk_outcome("U", 1.95, name="Under"),
                    ], line=4.5),
                    _mk_market(530, "Handicap", [
                        _mk_outcome("1", 2.60, name="Arsenal"),
                        _mk_outcome("2", 1.52, name="Chelsea"),
                    ], line=-1.5),
                    _mk_market(101, "1X2", [
                        _mk_outcome("1", 2.25),
                        _mk_outcome("X", 3.40),
                        _mk_outcome("2", 4.00),
                    ]),
                ],
            },
        },
    }
}

_V4_ODDS_BAYERN = {
    "data": {
        "fixtureId": 9004,
        "bookmakerOdds": {
            "pinnacle": {
                "markets": {
                    "101": {
                        "marketId": 101,
                        "marketName": "1X2",
                        "outcomes": {
                            "0": _mk_outcome("1", 1.95),
                            "1": _mk_outcome("X", 3.60),
                            "2": _mk_outcome("2", 3.90),
                        },
                    }
                }
            },
            "1xbet": {
                "markets": {
                    "101": {
                        "marketId": 101,
                        "marketName": "1X2",
                        "outcomes": {
                            "0": _mk_outcome("1", 2.15),
                            "1": _mk_outcome("X", 3.50),
                            "2": _mk_outcome("2", 3.60),
                        },
                    }
                }
            },
        },
    }
}

_V4_ODDS_INACTIVE = {
    "data": {
        "bookmakerOdds": {
            "pinnacle": {
                "markets": [
                    _mk_market(101, "1X2", [
                        _mk_outcome("1", 2.00),
                        _mk_outcome("X", 3.50),
                        _mk_outcome("2", 4.20),
                    ]),
                ]
            },
            "1xbet": {
                "markets": [
                    _mk_market(101, "1X2", [
                        _mk_outcome("1", 2.25),
                        _mk_outcome("X", 3.40, active=False),
                        _mk_outcome("2", 4.00),
                    ]),
                ]
            },
        }
    }
}

# Baloncesto: moneyline (2 vias) + total points + spread -4.5.
_V4_FIXTURES_BALONCESTO = {
    "data": [
        {
            "fixtureId": 9101,
            "sportId": 11,
            "participant1Name": "Los Angeles Lakers",
            "participant2Name": "Boston Celtics",
            "hasOdds": True,
            "statusName": "Pre-Game",
            "startTime": "2025-06-01T22:00:00Z",
            "leagueName": "NBA",
        }
    ]
}

_V4_ODDS_BALONCESTO = {
    "data": {
        "fixtureId": 9101,
        "bookmakerOdds": {
            "pinnacle": {
                "markets": [
                    _mk_market(900, "Total Points", [
                        _mk_outcome("O", 1.91, name="Over"),
                        _mk_outcome("U", 1.91, name="Under"),
                    ], line=214.5),
                    _mk_market(901, "Spread", [
                        _mk_outcome("1", 1.90, name="Los Angeles Lakers"),
                        _mk_outcome("2", 1.90, name="Boston Celtics"),
                    ], line=-4.5),
                    _mk_market(102, "Moneyline", [
                        _mk_outcome("1", 1.85, name="Los Angeles Lakers"),
                        _mk_outcome("2", 2.05, name="Boston Celtics"),
                    ]),
                ]
            },
            "1xbet": {
                "markets": [
                    _mk_market(900, "Total Points", [
                        _mk_outcome("O", 2.08, name="Over"),
                        _mk_outcome("U", 1.78, name="Under"),
                    ], line=214.5),
                    _mk_market(901, "Spread", [
                        _mk_outcome("1", 2.10, name="Los Angeles Lakers"),
                        _mk_outcome("2", 1.80, name="Boston Celtics"),
                    ], line=-4.5),
                    _mk_market(102, "Moneyline", [
                        _mk_outcome("1", 2.00, name="Los Angeles Lakers"),
                        _mk_outcome("2", 1.90, name="Boston Celtics"),
                    ]),
                ]
            },
        },
    }
}

_LEGACY_DEMO_PAYLOAD = {
    "data": [
        {
            "id": "evt_001",
            "commence_time": "2025-06-01T20:00:00Z",
            "league": {"name": "Premier League"},
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "bookmakers": {
                "Pinnacle": {
                    "markets": {
                        "h2h": {
                            "outcomes": [
                                {"name": "Home", "price": 2.00},
                                {"name": "Draw", "price": 3.50},
                                {"name": "Away", "price": 4.20},
                            ]
                        }
                    }
                },
                "1xBet": {"markets": {"h2h": {"Home": 2.25, "Draw": 3.40, "Away": 4.00}}},
            },
        },
        {
            "id": "evt_002",
            "start_time": "2025-06-01T22:00:00Z",
            "competition": {"name": "NBA"},
            "teams": {"home": "Lakers", "away": "Celtics"},
            "books": [
                {
                    "key": "pinnacle",
                    "markets": [
                        {"key": "moneyline", "outcomes": [
                            {"label": "Lakers", "odds": 1.85},
                            {"label": "Celtics", "odds": 2.05},
                        ]}
                    ],
                },
                {
                    "key": "onexbet",
                    "markets": [
                        {"key": "moneyline", "outcomes": [
                            {"label": "Lakers", "odds": 1.95},
                            {"label": "Celtics", "odds": 1.95},
                        ]}
                    ],
                },
            ],
        },
        {"id": "evt_003", "name": "Evento sin cuotas"},
    ]
}


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = "" if payload is None else json.dumps(payload)[:200]
        self.headers: Dict[str, str] = {}

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("sin JSON")
        return self._payload


class _FakeSession:
    """Sesion falsa: devuelve respuestas en orden y guarda las llamadas."""

    def __init__(self, responses: List[_FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: List[Tuple[str, Dict[str, Any], Dict[str, str]]] = []

    def get(self, url: str, params: Optional[Dict[str, Any]] = None,
            headers: Optional[Dict[str, str]] = None, timeout: Optional[int] = None) -> _FakeResponse:
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        if not self.responses:
            raise AssertionError(f"Llamada inesperada a {url}")
        return self.responses.pop(0)


class _FlakySession:
    """Sesion que falla (sin respuesta HTTP) las primeras N llamadas."""

    def __init__(
        self,
        failures: int,
        response: Optional[_FakeResponse] = None,
        error: Optional[Exception] = None,
    ) -> None:
        self.failures = failures
        self.response = response or _FakeResponse(200, {"data": []})
        self.error = error
        self.calls = 0

    def get(self, url: str, params: Optional[Dict[str, Any]] = None,
            headers: Optional[Dict[str, str]] = None, timeout: Optional[int] = None) -> _FakeResponse:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error or requests.exceptions.ConnectionError(
                "HTTPSConnectionPool(host='api.oddspapi.io', port=443): Max retries exceeded "
                'with url: /v4/fixtures (Caused by NameResolutionError("Failed to resolve '
                "'api.oddspapi.io' ([Errno 8] nodename nor servname provided, or not known)\"))"
            )
        return self.response


def _selftest() -> None:
    import os
    import re
    import tempfile

    # ---- 1. Fixtures v4 ---------------------------------------------------
    fixtures = parse_fixtures(_V4_FIXTURES)
    assert len(fixtures) == 4, len(fixtures)
    pregame = [fixture for fixture in fixtures if fixture.is_pregame]
    assert [fixture.fixture_id for fixture in pregame] == ["9001", "9004"], pregame
    assert pregame[0].home == "Arsenal" and pregame[0].away == "Chelsea"
    assert pregame[0].league == "Premier League"
    assert pregame[0].sport_id == 10

    # ---- 2. h2h + mercados secundarios de futbol --------------------------
    football = parse_fixture_odds(_V4_ODDS_FUTBOL, pregame[0], "Fútbol", True)
    assert football is not None
    assert football.prices("pinnacle", "h2h") == {"HOME": 2.0, "DRAW": 3.5, "AWAY": 4.2}
    assert football.prices("1xbet", "h2h") == {"HOME": 2.25, "DRAW": 3.4, "AWAY": 4.0}

    expected = {
        "h2h",
        "total_goals:2.5",
        "total_corners:9.5",
        "total_cards:4.5",
        "spread:-1.5",
    }
    assert set(football.markets()) == expected, sorted(football.markets())
    assert football.markets()[0] == "h2h"

    # Linea 3.5 solo en Pinnacle -> no se empareja
    assert "total_goals:3.5" not in football.odds
    # Segundo tiempo y team totals quedan fuera
    assert "total_corners:5.5" not in football.odds
    assert "total_goals:1.5" not in football.odds
    # Double chance (3 vias) no se cuela como h2h ni como secundario
    assert football.prices("pinnacle", "h2h")["HOME"] == 2.0

    goals = football.prices("pinnacle", "total_goals:2.5")
    assert goals == {"OVER": 1.95, "UNDER": 1.90}, goals
    assert football.prices("1xbet", "total_goals:2.5") == {"OVER": 2.10, "UNDER": 1.80}

    corners = football.prices("pinnacle", "total_corners:9.5")
    assert corners == {"OVER": 1.90, "UNDER": 1.90}, corners
    cards = football.prices("1xbet", "total_cards:4.5")
    assert cards == {"OVER": 1.85, "UNDER": 1.95}, cards
    handicap = football.prices("pinnacle", "spread:-1.5")
    assert handicap == {"HOME": 2.30, "AWAY": 1.60}, handicap

    # ---- 3. Linea distinta entre casas -> no hay mercado -------------------
    mismatched = json.loads(json.dumps(_V4_ODDS_FUTBOL))
    for market in mismatched["data"]["bookmakerOdds"]["1xbet"]["markets"]:
        if market.get("marketName") == "Total Corners":
            market["line"] = 10.5
    mismatched_event = parse_fixture_odds(mismatched, pregame[0], "Fútbol", True)
    assert mismatched_event is not None
    assert "total_corners:9.5" not in mismatched_event.odds
    assert "total_corners:10.5" not in mismatched_event.odds

    # ---- 4. Linea leida del nombre/bookmakerMarketId -----------------------
    id_payload = {
        "data": {
            "bookmakerOdds": {
                "pinnacle": {
                    "markets": [
                        {
                            "marketId": 777,
                            "bookmakerMarketId": "TOTAL_CORNERS_9.5",
                            "outcomes": [
                                _mk_outcome("O", 1.90, name="Over"),
                                _mk_outcome("U", 1.90, name="Under"),
                            ],
                        }
                    ]
                },
                "1xbet": {
                    "markets": [
                        {
                            "marketId": 777,
                            "bookmakerMarketId": "TOTAL_CORNERS_9.5",
                            "outcomes": [
                                _mk_outcome("O", 2.05, name="Over"),
                                _mk_outcome("U", 1.80, name="Under"),
                            ],
                        }
                    ]
                },
            }
        }
    }
    id_event = parse_fixture_odds(id_payload, pregame[0], "Fútbol", True)
    assert id_event is not None and "total_corners:9.5" in id_event.odds, id_event.odds

    # ---- 5. Baloncesto: total points + spread ------------------------------
    basket_fixture = parse_fixtures(_V4_FIXTURES_BALONCESTO)[0]
    basketball = parse_fixture_odds(_V4_ODDS_BALONCESTO, basket_fixture, "Baloncesto", False)
    assert basketball is not None
    assert basketball.prices("pinnacle", "h2h") == {"HOME": 1.85, "AWAY": 2.05}
    points = basketball.prices("pinnacle", "total_points:214.5")
    assert points == {"OVER": 1.91, "UNDER": 1.91}, points
    spread = basketball.prices("pinnacle", "spread:-4.5")
    assert spread == {"HOME": 1.90, "AWAY": 1.90}, spread
    # El "Total Points" no debe clasificarse como goles
    assert "total_goals:214.5" not in basketball.odds

    # ---- 6. Outcome inactivo: se ignora ------------------------------------
    inactive = parse_fixture_odds(_V4_ODDS_INACTIVE, pregame[0], "Fútbol", True)
    assert inactive is not None
    assert "DRAW" not in inactive.prices("1xbet", "h2h"), inactive.odds

    # ---- 7. Flujo del cliente: 1 fixtures + N odds -------------------------
    # Los payloads sinteticos usan ids propios y no el catalogo real: se
    # desactiva el catalogo para que estos tests (y el modo --demo) usen la
    # heuristica y no dependan de data/markets_cache.json.
    original_catalog_flag = config.USE_MARKET_CATALOG
    config.USE_MARKET_CATALOG = False
    fd, tmp = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.unlink(tmp)
    try:
        session = _FakeSession([
            _FakeResponse(200, _V4_FIXTURES),
            _FakeResponse(200, _V4_ODDS_FUTBOL),
            _FakeResponse(200, _V4_ODDS_BAYERN),
        ])
        budget = RequestBudget(tmp, daily_limit=8, monthly_limit=250)
        client = OddsPapiClient(api_key="fake", budget=budget, session=session)
        events = client.get_usable_events(
            "futbol",
            max_fixtures=2,
            now=datetime(2025, 5, 1, tzinfo=timezone.utc),
        )

        assert len(events) == 2, [event.label for event in events]
        assert budget.used_today == 3, budget.used_today  # 1 fixtures + 2 odds
        assert len(events[0].markets()) == 5  # h2h + 4 secundarios

        url, params, _ = session.calls[0]
        assert url == "https://api.oddspapi.io/v4/fixtures", url
        assert params["sportId"] == 10 and params["apiKey"] == "fake"
        iso = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        assert iso.match(params["from"]) and iso.match(params["to"]), params
        assert params["to"] > params["from"]

        url, params, _ = session.calls[1]
        assert url == "https://api.oddspapi.io/v4/odds", url
        assert params["fixtureId"] == "9001"
        assert params["bookmakers"] == "pinnacle,1xbet"
        assert params["apiKey"] == "fake"

        ids = [call[1]["fixtureId"] for call in session.calls[1:]]
        assert ids == ["9001", "9004"], ids

        # ---- 7b. Pausa preventiva antes de cada /v4/odds -------------------
        # Se usa un reloj falso para no dormir 1,5 s por llamada. Debe haber
        # exactamente una pausa por consulta de cuotas y ninguna por fixtures.
        class _Reloj:
            def __init__(self) -> None:
                self.sleeps: List[float] = []

            def sleep(self, seconds: float) -> None:
                self.sleeps.append(float(seconds))

        reloj = _Reloj()
        session_pausa = _FakeSession([
            _FakeResponse(200, _V4_FIXTURES),
            _FakeResponse(200, _V4_ODDS_FUTBOL),
            _FakeResponse(200, _V4_ODDS_BAYERN),
        ])
        budget_pausa = RequestBudget(tmp, daily_limit=8, monthly_limit=250)
        cliente_pausa = OddsPapiClient(
            api_key="fake",
            budget=budget_pausa,
            session=session_pausa,
            odds_pause=1.5,
        )
        reloj_real = globals()["time"]
        globals()["time"] = reloj
        try:
            cliente_pausa.get_usable_events(
                "futbol",
                max_fixtures=2,
                now=datetime(2025, 5, 1, tzinfo=timezone.utc),
            )
        finally:
            globals()["time"] = reloj_real
        assert reloj.sleeps == [1.5, 1.5], reloj.sleeps
        # El valor por defecto sale de config y no puede ser cero.
        assert config.ODDS_PAUSE_SECONDS > 0, "la pausa preventiva debe estar activa"
        assert OddsPapiClient(api_key="fake").odds_pause == config.ODDS_PAUSE_SECONDS
        print("oddspapi_client: pausa preventiva antes de /v4/odds OK")

        # ---- 8. Se detiene al agotar el presupuesto -----------------------
        session2 = _FakeSession([
            _FakeResponse(200, _V4_FIXTURES),
            _FakeResponse(200, _V4_ODDS_FUTBOL),
        ])
        budget2 = RequestBudget(tmp, daily_limit=2, monthly_limit=250)
        budget2.data["requests_today"] = 0
        client2 = OddsPapiClient(api_key="fake", budget=budget2, session=session2)
        events2 = client2.get_usable_events(
            "futbol",
            max_fixtures=5,
            now=datetime(2025, 5, 1, tzinfo=timezone.utc),
        )
        assert len(events2) == 1, len(events2)
        assert budget2.used_today == 2, budget2.used_today
        assert budget2.remaining_today == 0
    finally:
        config.USE_MARKET_CATALOG = original_catalog_flag
        try:
            os.unlink(tmp)
        except OSError:
            pass

    # ---- 9. Parser legacy --------------------------------------------------
    legacy = parse_events(_LEGACY_DEMO_PAYLOAD, "Fútbol")
    assert len(legacy) == 2, len(legacy)
    assert legacy[0].prices("pinnacle") == {"HOME": 2.0, "DRAW": 3.5, "AWAY": 4.2}
    assert legacy[1].prices("1xbet")["HOME"] == 1.95

    # ---- 10. Formato REAL v4 + catalogo de mercados -----------------------
    # markets es dict {marketId: {...}}, outcomes dict {outcomeId: {...}},
    # la cuota esta en players["0"], y no hay nombres ni marketId dentro.
    def _real_outcome(price: float, active: bool = True) -> Dict[str, Any]:
        return {"players": {"0": {"active": active, "price": price, "bookmakerOutcomeId": "9"}}}

    real_catalog = {
        "101": MarketMeta("101", "Full Time Result", "1x2", "fulltime", 0.0, 10,
                          {"101": "1", "102": "X", "103": "2"}),
        "10310": MarketMeta("10310", "Over Under Full Time", "totals", "fulltime", 2.5, 10,
                            {"10310": "Over", "10311": "Under"}),
        "10260": MarketMeta("10260", "Over Under First Half", "totals", "p1", 1.5, 10,
                            {"10260": "Over", "10261": "Under"}),
        "10598": MarketMeta("10598", "Asian Handicap First Half", "spreads", "p1", -0.75, 10,
                            {"10598": "1", "10599": "2"}),
        "10799": MarketMeta("10799", "Corners - Over Under Full Time", "totals-corners",
                            "fulltime", 9.5, 10, {"10799": "Over", "10800": "Under"}),
        "101547": MarketMeta("101547", "Corners - Over Under First Half", "totals-corners",
                             "p1", 4.5, 10, {"101547": "Over", "101548": "Under"}),
    }
    real_payload = {
        "fixtureId": "id-real-1",
        "sportId": 10,
        "bookmakerOdds": {
            "pinnacle": {
                "suspended": False,
                "bookmakerIsActive": True,
                "markets": {
                    "101": {"marketActive": True, "outcomes": {
                        "101": _real_outcome(1.40), "102": _real_outcome(4.75), "103": _real_outcome(8.00)}},
                    "10310": {"marketActive": True, "outcomes": {
                        "10310": _real_outcome(1.95), "10311": _real_outcome(1.90)}},
                    "10260": {"marketActive": True, "outcomes": {
                        "10260": _real_outcome(1.50), "10261": _real_outcome(2.60)}},
                    "10598": {"marketActive": True, "outcomes": {
                        "10598": _real_outcome(1.90), "10599": _real_outcome(1.90)}},
                    "10799": {"marketActive": True, "outcomes": {
                        "10799": _real_outcome(1.90), "10800": _real_outcome(1.90)}},
                    "101547": {"marketActive": True, "outcomes": {
                        "101547": _real_outcome(1.80), "101548": _real_outcome(1.95)}},
                },
            },
            "1xbet": {
                "suspended": False,
                "bookmakerIsActive": True,
                "markets": {
                    # suspendido por la casa: NO debe usarse
                    "101": {"marketActive": False, "outcomes": {
                        "101": _real_outcome(1.47), "102": _real_outcome(4.60), "103": _real_outcome(7.80)}},
                    "10310": {"marketActive": True, "outcomes": {
                        "10310": _real_outcome(2.10), "10311": _real_outcome(1.80)}},
                    # 1a parte: debe excluirse (mercado distinto)
                    "10260": {"marketActive": True, "outcomes": {
                        "10260": _real_outcome(1.70), "10261": _real_outcome(2.20)}},
                    "10598": {"marketActive": True, "outcomes": {
                        "10598": _real_outcome(2.05), "10599": _real_outcome(1.75)}},
                    "10799": {"marketActive": True, "outcomes": {
                        "10799": _real_outcome(2.05), "10800": _real_outcome(1.76)}},
                    # un lado inactivo: la linea debe descartarse
                    "101547": {"marketActive": True, "outcomes": {
                        "101547": _real_outcome(1.80, active=False), "101548": _real_outcome(1.95)}},
                },
            },
        },
    }
    real_event = parse_fixture_odds(real_payload, pregame[0], "Fútbol", True, real_catalog)
    assert real_event is not None
    assert real_event.markets() == ["h2h", "total_corners:9.5", "total_goals:2.5"], real_event.markets()
    assert real_event.prices("pinnacle", "total_goals:2.5") == {"OVER": 1.95, "UNDER": 1.90}
    assert real_event.prices("1xbet", "total_corners:9.5") == {"OVER": 2.05, "UNDER": 1.76}
    assert "1xbet" not in {book for books in real_event.odds["h2h"].values() for book in books}, \
        "el 1X2 suspendido de 1xbet no debe usarse"
    assert "total_goals:1.5" not in real_event.odds, "la 1a parte no es el partido completo"
    assert "spread:-0.75" not in real_event.odds, "el handicap de 1a parte debe excluirse"
    assert "total_corners_h1:4.5" not in real_event.odds, "corners 1a parte sin ambas casas completas"
    print("oddspapi_client: formato real v4 OK")

    # ---- 11. Cache del catalogo (compacta y respuesta cruda) --------------
    fd, tmp_cat = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        save_catalog(tmp_cat, real_catalog, [10, 11])
        loaded = load_catalog(tmp_cat, ttl_days=7, sport_ids=[10, 11])
        assert set(loaded) == set(real_catalog), loaded.keys()
        meta = loaded["10799"]
        assert (meta.market_type, meta.period, meta.line) == ("totals-corners", "fulltime", 9.5)
        assert meta.outcomes["10799"] == "Over"
        # TTL 0 -> siempre caducado (fuerza descarga)
        assert load_catalog(tmp_cat, ttl_days=0) == {}, "ttl 0 debe forzar recarga"
        # Respuesta cruda de /v4/markets (lista) -> se normaliza
        raw_payload = [
            {"marketId": 101, "marketName": "Full Time Result", "marketType": "1x2",
             "period": "fulltime", "handicap": 0.0, "sportId": 10,
             "outcomes": [{"outcomeId": 101, "outcomeName": "1"},
                          {"outcomeId": 102, "outcomeName": "X"},
                          {"outcomeId": 103, "outcomeName": "2"}]},
            {"marketId": 999, "marketName": "Otro deporte", "marketType": "totals",
             "period": "fulltime", "handicap": 1.0, "sportId": 99, "outcomes": []},
        ]
        Path(tmp_cat).write_text(json.dumps(raw_payload), encoding="utf-8")
        normalized = load_catalog(tmp_cat, ttl_days=7, sport_ids=[10, 11])
        assert set(normalized) == {"101"}, normalized.keys()
        assert normalized["101"].line == 0.0
        print("oddspapi_client: cache de catalogo OK")
    finally:
        try:
            os.unlink(tmp_cat)
        except OSError:
            pass

    # ---- 12. Presupuesto persistente --------------------------------------
    fd, tmp = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.unlink(tmp)
    try:
        budget = RequestBudget(tmp, daily_limit=2, monthly_limit=10)
        assert budget.remaining_today == 2
        budget.register()
        budget.register()
        assert budget.status()["peticiones_hoy"] == 2
        try:
            budget.check()
            raise AssertionError("deberia haber lanzado BudgetExceeded")
        except BudgetExceeded:
            pass
        budget2 = RequestBudget(tmp, daily_limit=2, monthly_limit=10)
        assert budget2.used_today == 2, "el contador debe persistir"

        # Filtro estricto pre-partido: margen de 5 min y medianoche UTC fuera.
        now_filter = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
        assert starts_after_cutoff("2026-11-22T12:05:01Z", now_filter)
        assert not starts_after_cutoff("2026-11-22T12:05:00Z", now_filter)
        assert not starts_after_cutoff("2026-11-22T11:59:59Z", now_filter)
        assert not starts_after_cutoff("2026-11-22T00:00:00Z", now_filter)
        assert not starts_after_cutoff("", now_filter)
        assert is_midnight_utc("2026-11-22T00:00:00.000Z")
        assert not is_midnight_utc("2026-11-22T12:00:00Z")


        # ---- 13. Zona horaria: fechas legibles en hora local --------------
        tz_fixture = Fixture(
            fixture_id="tz-1", sport_id=10, home="A", away="B",
            start_time="2026-11-14T00:00:00.000Z",
        )
        tz_expected = timeutil.format_kickoff("2026-11-14T00:00:00.000Z")
        assert tz_fixture.start_time_local == tz_expected, tz_fixture.start_time_local
        assert tz_fixture.start_time_local.endswith(f" {timeutil.LABEL}")
        # El EventOdds expone la hora local; Fixture conserva el ISO UTC.
        assert football.start_time.endswith(f" {timeutil.LABEL}"), football.start_time
        assert pregame[0].start_time.endswith("Z"), pregame[0].start_time
        # El reinicio diario del presupuesto usa el dia LOCAL, no el UTC.
        assert budget2.status()["fecha"] == timeutil.day_key(), budget2.status()
        print("oddspapi_client: fechas en hora local OK")
        print("oddspapi_client v4: todos los tests OK")
        print(f"  Fixtures Pre-Game : {[f.fixture_id for f in pregame]}")
        print(f"  Mercados futbol   : {football.markets()}")
        print(f"  Mercados basket   : {basketball.markets()}")
        print(f"  Uso persistido    : {budget2.status()}")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass

    # ---- 14. Fallos sin respuesta HTTP: no gastan plan --------------------
    fd, tmp_net = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.unlink(tmp_net)

    class _Clock:
        """Reemplaza al modulo time para no dormir 15 s de verdad."""

        def __init__(self) -> None:
            self.sleeps: List[float] = []

        def sleep(self, seconds: float) -> None:
            self.sleeps.append(float(seconds))

    clock = _Clock()
    real_time = globals()["time"]
    globals()["time"] = clock  # solo afecta a este modulo
    try:
        # (a) DNS / Wi-Fi caida: 2 fallos y acierto al tercer intento. El
        #     presupuesto solo cuenta la respuesta que si llego.
        budget_n = RequestBudget(tmp_net, daily_limit=8, monthly_limit=250)
        flaky = _FlakySession(failures=2)
        client_n = OddsPapiClient(api_key="fake", budget=budget_n, session=flaky)
        assert client_n._request("/v4/fixtures", {}) == {"data": []}
        assert flaky.calls == 3, flaky.calls
        assert clock.sleeps == [LOCAL_NETWORK_RETRY_DELAY] * 2, clock.sleeps
        assert budget_n.used_today == 1, "solo la respuesta HTTP consume plan"
        assert budget_n.used_month == 1, budget_n.used_month

        # (b) Sin conexion nunca: 3 intentos, 2 esperas de 15 s y 0 gastado.
        esperado = min(config.MAX_RETRIES + 1, LOCAL_NETWORK_MAX_ATTEMPTS)
        clock.sleeps.clear()
        caido = _FlakySession(failures=99)
        client_caido = OddsPapiClient(api_key="fake", budget=budget_n, session=caido)
        try:
            client_caido._request("/v4/odds", {})
            raise AssertionError("deberia lanzar OddsPapiError")
        except OddsPapiError as exc:
            assert "No se pudo consultar OddsPapi" in str(exc), exc
        assert caido.calls == esperado, caido.calls
        assert clock.sleeps == [LOCAL_NETWORK_RETRY_DELAY] * (esperado - 1), clock.sleeps
        assert budget_n.used_today == 1, "los fallos de red no descuentan presupuesto"

        # (c) Timeout sin respuesta: tampoco gasta (backoff normal de config).
        clock.sleeps.clear()
        lento = _FlakySession(failures=1, error=requests.exceptions.ReadTimeout("read timed out"))
        client_lento = OddsPapiClient(api_key="fake", budget=budget_n, session=lento)
        assert client_lento._request("/v4/odds", {}) == {"data": []}
        assert lento.calls == 2, lento.calls
        assert clock.sleeps == [config.RETRY_BACKOFF], clock.sleeps
        assert budget_n.used_today == 2, "el timeout no gasta; la respuesta si"

        # (d) Un 429 si es una respuesta HTTP real: se descuenta (429 + 200).
        clock.sleeps.clear()
        limitado = _FakeResponse(429)
        limitado.headers["Retry-After"] = "0"
        client_limitado = OddsPapiClient(
            api_key="fake",
            budget=budget_n,
            session=_FakeSession([limitado, _FakeResponse(200, {"data": []})]),
        )
        assert client_limitado._request("/v4/odds", {}) == {"data": []}
        assert budget_n.used_today == 4, budget_n.used_today
        assert clock.sleeps == [0.0], clock.sleeps
        print("oddspapi_client: fallos de red sin gastar presupuesto OK")
    finally:
        globals()["time"] = real_time
        try:
            os.unlink(tmp_net)
        except OSError:
            pass


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO)
    _selftest()
