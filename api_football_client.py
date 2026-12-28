"""
api_football_client.py
======================
Fuente de datos PARALELA para futbol: API-Football v3 (api-sports.io).

Se consulta DESPUES de OddsPapi y NO consume su plan: tiene su propio contador
persistente en ``data/apifootball_usage.json`` con su propio tope diario. Genera
los mismos ``EventOdds`` que OddsPapi, asi que ambos proveedores alimentan el
mismo motor de valor (+EV), el mismo tope de cuota (``MAX_ODDS``) y la misma
base de datos.

Flujo (1 peticion de fixtures por dia + 1 de cuotas por partido):
    1. ``GET /fixtures?date=HOY&status=NS``  (1 peticion) -> indice de partidos
       sin empezar (id -> equipos, liga, hora). Si quedan pocos partidos hoy se
       consulta tambien el dia siguiente.
    2. ``GET /odds?fixture=<id>``             (1 peticion por partido) -> todas
       las casas de ese partido (Pinnacle y 1xBet incluidas) en una respuesta.

Por que NO paginar ``/odds?date``: el plan Free limita ``page`` a un maximo de
3 (``Free plans are limited to a maximum value of 3 for the Page parameter``),
asi que a partir de la pagina 4 la API devuelve error y la mayoria de la jornada
queda sin revisar. Consultar partido a partido no tiene ese tope: cada
peticion rinde todas las casas de un partido concreto. Se ordenan los partidos
por hora de inicio y se gastan como maximo ``APIFOOTBALL_CALLS_PER_RUN``
consultas de cuotas por corrida, con pausa entre llamadas.

``get_fixture_odds()`` es la pieza que usa el escaneo; ``get_usable_events()``
recorre los partidos proximos del dia (y manana si faltan horas) hasta el tope.

De cada respuesta de /odds se extraen SOLO las casas Pinnacle (referencia) y
1xBet (ejecucion) y los mercados que el motor sabe evaluar::

    "Match Winner"        -> h2h                    (HOME / DRAW / AWAY)
    "Goals Over/Under"    -> total_goals:<linea>    (OVER / UNDER)
    "Asian Handicap"      -> spread:<linea local>   (HOME / AWAY)
    "Corners Over Under"  -> total_corners:<linea>  (OVER / UNDER)
    "Cards Over/Under"    -> total_cards:<linea>    (OVER / UNDER)

Se descartan:
    - mercados de 1a/2a parte ("First Half", "2nd Half", "HT"): etiquetarlos
      como partido completo produciria EV falsos;
    - "Handicap Result", que es un 1X2 con linea y no un handicap de 2 vias;
    - lineas partidas ("-0.5/1", "+1/1.5"), por ambiguas;
    - "Both Teams Score" y cualquier mercado que el motor no sepa evaluar.

Emparejamiento: las cuotas se guardan por ``familia:linea`` exacta, igual que
OddsPapi. En los totales (goles, corners, tarjetas) la pareja es
Over/Under de la misma linea. En ``Asian Handicap`` la pareja de un mercado es
"Home +L" y "Away +L" con el MISMO numero (las probabilidades de los dos lados
suman ~1), asi que la clave es ``spread:L`` sin cambiar el signo: invertirlo
emparejaria las selecciones contrarias y generaria EVs falsos enormes.
Tambien se normaliza el formato de la linea, porque la misma linea llega como
"10" en una casa y "10.0" en otra (o "+0" y "-0"). Si Pinnacle y 1xBet no
cotizan la MISMA linea con las dos selecciones completas, el mercado se
descarta: es preferible perder una senal a calcular un EV mal emparejado.

Presupuesto: plan gratuito de 100 peticiones/dia; ``APIFOOTBALL_DAILY_LIMIT``
(90 por defecto) deja margen. El contador se reinicia a medianoche local
(00:00 VET), igual que el de OddsPapi. Ademas, el plan Free solo acepta 10
peticiones/minuto: ``_throttle()`` mantiene una ventana movil de 9 peticiones
cada 62 s aunque la pausa configurada sea menor, y un 429 aborta la fuente en
esa corrida.

Autotest:  python3 api_football_client.py
"""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import requests

import config
import state_store
import timeutil
from oddspapi_client import EventOdds, normalize_book_name

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Errores
# ---------------------------------------------------------------------------
class ApiFootballError(RuntimeError):
    """Error generico de API-Football."""


class ApiFootballBudgetExceeded(ApiFootballError):
    """Presupuesto de peticiones de API-Football agotado (dia o corrida)."""


class ApiFootballAuthError(ApiFootballError):
    """Clave de API-Football ausente o rechazada por el servidor."""


class ApiFootballRateLimited(ApiFootballError):
    """API-Football devolvio 429: se supero el limite de peticiones/minuto."""


# ---------------------------------------------------------------------------
# Normalizacion de textos
# ---------------------------------------------------------------------------
def _norm(text: Any) -> str:
    """Minusculas, sin acentos y sin espacios sobrantes (conserva '/' y '+'/'-')."""
    if text is None:
        return ""
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.lower().replace("_", " ").split())


# ---------------------------------------------------------------------------
# Clasificacion de mercados
# ---------------------------------------------------------------------------
# API-Football mezcla en la misma casa mercados de ambitos MUY distintos con
# nombres parecidos. Verificado con datos reales de Pinnacle y 1xBet:
#
#   'Corners 1x2'                 <- 1X2 de corners, NO el del partido
#   'Home Corners Over/Under'     <- corners SOLO del local
#   'Away Corners Over/Under'     <- corners SOLO del visitante
#   'Corners Asian Handicap'      <- handicap de corners
#   'Cards Asian Handicap'        <- handicap de tarjetas
#   'Total - Home' / 'Total - Away'  <- goles de un solo equipo
#
# Si se cuelan en la familia equivocada, el devigging compara cosas que no son
# y produce EVs falsos enormes (p. ej. 'Corners 1x2' dentro de 'h2h').
# Por eso primero se descarta cualquier bet con marca de ambito y solo despues
# se clasifica:
#   - marcas de equipo ("home", "away", "team")
#   - marcas de parte ("half", "1st", "2nd", "ht/")
#   - mercados de resultado, ambos marcan, marcador exacto, etc.
_SCOPE_BLOCKERS = (
    "home",
    "away",
    "team",
    "half",
    "1st",
    "2nd",
    "ht/",
    " ht",
    "quarter",
    "result",
    "1x2",
    "double chance",
    "draw no bet",
    "both teams",
    "exact score",
    "correct score",
    "highest scoring",
    "to score",
    "win to nil",
    "clean sheet",
    "multigoal",
    "odd/even",
    "race to",
    "to qualify",
)

# Nombres exactos que SI son el 1X2 del partido completo.
_EXACT_H2H = ("match winner", "1x2", "moneyline")

_TOTAL_FAMILIES = ("total_goals", "total_corners", "total_cards")

_TOTAL_VALUE_RE = re.compile(r"^(over|under)\s*([+-]?\d+(?:\.\d+)?)$", re.IGNORECASE)
_HANDICAP_VALUE_RE = re.compile(r"^(home|away)\s*([+-]?\d+(?:\.\d+)?)$", re.IGNORECASE)

_OUTCOME_MAP = {
    "home": "HOME",
    "1": "HOME",
    "local": "HOME",
    "home team": "HOME",
    "draw": "DRAW",
    "x": "DRAW",
    "empate": "DRAW",
    "tie": "DRAW",
    "away": "AWAY",
    "2": "AWAY",
    "away team": "AWAY",
    "visitante": "AWAY",
}


def classify_bet(name: Any) -> Optional[str]:
    """Familia interna del mercado a partir del nombre del bet.

    Devuelve ``"h2h"``, ``"total_goals"``, ``"total_corners"``,
    ``"total_cards"``, ``"spread"`` o ``None`` si el mercado se descarta (otro
    ambito: una parte, un solo equipo, corners/cards con resultado, etc.).
    """
    text = _norm(name)
    if not text:
        return None

    # 1) 1X2 del partido completo: solo si el nombre es exactamente ese.
    if text in _EXACT_H2H:
        return "h2h"

    # 2) Cualquier marca de ambito (equipo, parte, resultado) fuera.
    for hint in _SCOPE_BLOCKERS:
        if hint in text:
            return None

    is_corners = "corner" in text
    is_cards = "card" in text

    # 3) Handicap: solo el del partido; el de corners/cards no se evalua.
    if "handicap" in text or "spread" in text:
        if is_corners or is_cards:
            return None
        return "spread"

    # 4) Totales: goles, corners y tarjetas del partido completo.
    if is_corners:
        return "total_corners" if ("over" in text or "total" in text) else None
    if is_cards:
        return "total_cards" if ("over" in text or "total" in text) else None
    if "goals over" in text or "total goals" in text:
        return "total_goals"
    return None


def parse_total_value(value: Any) -> Optional[Tuple[str, str]]:
    """'Over 2.5' -> ('OVER', '2.5'). Rechaza lineas partidas ('Over 2/2.5')."""
    text = str(value if value is not None else "").strip()
    if not text or "/" in text:
        return None
    match = _TOTAL_VALUE_RE.match(text)
    if not match:
        return None
    side, line = match.groups()
    return ("OVER" if side.lower() == "over" else "UNDER"), line


def parse_handicap_value(value: Any) -> Optional[Tuple[str, str]]:
    """'Home -1.5' -> ('HOME', '-1.5'); 'Away +1.5' -> ('AWAY', '+1.5')."""
    text = str(value if value is not None else "").strip()
    if not text or "/" in text:
        return None
    match = _HANDICAP_VALUE_RE.match(text)
    if not match:
        return None
    side, line = match.groups()
    return ("HOME" if side.lower() == "home" else "AWAY"), line


def canonical_line(line: Any) -> str:
    """Linea canonica para emparejar Pinnacle y 1xBet.

    API-Football no unifica el formato entre casas: la misma linea llega como
    "10" en un libro y "10.0" en otro (o "+0" en uno y "-0" en otro). Sin
    normalizar, esos mercados quedan partidos en dos claves distintas y jamas
    se emparejan.

        "10" -> "10", "10.0" -> "10", "2.50" -> "2.5", "-0" -> "0", "2.25" -> "2.25"
    """
    try:
        value = float(str(line).strip())
    except (TypeError, ValueError):
        return str(line).strip()
    if value == 0:
        return "0"
    return f"{value:g}"


def spread_market_key(line: Any) -> str:
    """Clave de mercado del handicap: ``spread:<linea del local>``.

    Convencion de API-Football (verificado con datos reales): dentro de
    ``Asian Handicap`` la pareja de un mismo mercado son "Home +L" y
    "Away +L", es decir el MISMO numero para los dos lados. Ejemplo Pinnacle:

        'Home +0.25' 3.94 / 'Away +0.25' 1.27   (1/3.94 + 1/1.27 = 1.041)

    Las probabilidades suman ~1, asi que son las dos caras del mismo mercado y
    NO hay que cambiar el signo al lado visitante (hacerlo emparejaria las
    selecciones contrarias y produciria EVs falsos enormes). La clave es el
    numero de la linea tal cual, igual que en OddsPapi (``spread:{line:g}``).
    """
    return f"spread:{canonical_line(line)}"


# ---------------------------------------------------------------------------
# Parseo de /fixtures
# ---------------------------------------------------------------------------
def parse_fixtures(payload: Any) -> List[Dict[str, Any]]:
    """Lista de partidos de la respuesta de /fixtures (tolerante a fallos)."""
    if not isinstance(payload, Mapping):
        return []
    response = payload.get("response")
    if not isinstance(response, list):
        return []
    return [item for item in response if isinstance(item, Mapping)]


def parse_odds_entries(payload: Any) -> List[Dict[str, Any]]:
    """Entradas de una pagina de /odds (cada una es un partido con cuotas)."""
    if not isinstance(payload, Mapping):
        return []
    response = payload.get("response")
    if not isinstance(response, list):
        return []
    return [item for item in response if isinstance(item, Mapping)]


def fixture_index(fixtures: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Indice ``id de partido -> fixture`` para cruzar con /odds."""
    index: Dict[str, Dict[str, Any]] = {}
    for fixture in fixtures:
        fixture_id = str((fixture.get("fixture") or {}).get("id") or "")
        if fixture_id:
            index[fixture_id] = fixture
    return index


def fixture_names(fixture: Mapping[str, Any]) -> Tuple[str, str]:
    """(local, visitante) de un elemento de /fixtures."""
    teams = fixture.get("teams") or {}
    home = ((teams.get("home") or {}).get("name")) or ""
    away = ((teams.get("away") or {}).get("name")) or ""
    return str(home).strip(), str(away).strip()


def fixture_is_pregame(fixture: Mapping[str, Any]) -> bool:
    """True si el partido aun no ha empezado (status corto 'NS', etc.)."""
    status = ((fixture.get("fixture") or {}).get("status") or {})
    short = str((status.get("short") if isinstance(status, Mapping) else "") or "").upper()
    return short in {"NS", "TBD"} or short == ""


def fixture_start_time(fixture: Mapping[str, Any]) -> str:
    """Fecha UTC del partido tal y como la da API-Football (ISO con offset)."""
    info = fixture.get("fixture") or {}
    return str(info.get("date") or "")


def next_day_key(date_str: str) -> str:
    """Dia siguiente ``YYYY-MM-DD`` (si ``date_str`` no es ISO, lo devuelve igual)."""
    try:
        return (datetime.fromisoformat(date_str) + timedelta(days=1)).date().isoformat()
    except ValueError:
        return date_str


def fixture_sort_key(fixture: Mapping[str, Any]) -> Tuple[int, float, str]:
    """Ordena por hora de inicio real; los partidos sin fecha valida van al final."""
    moment = timeutil.parse_moment(fixture_start_time(fixture))
    fixture_id = str((fixture.get("fixture") or {}).get("id") or "")
    if moment is None:
        return (1, 0.0, fixture_id)
    return (0, moment.timestamp(), fixture_id)



# ---------------------------------------------------------------------------
# Parseo de /odds
# ---------------------------------------------------------------------------
def _as_price(value: Any) -> Optional[float]:
    """Cuota decimal valida (> 1.0) o None."""
    try:
        price = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None
    if price <= 1.0:
        return None
    return price


def _set_price(
    odds: Dict[str, Dict[str, Dict[str, float]]],
    market: str,
    outcome: str,
    book: str,
    price: float,
) -> None:
    """odds[mercado][resultado][casa] = cuota.

    Gana el PRIMER valor: API-Football repite algunos bets con el mismo nombre
    (p. ej. distintos ambitos) y quedarse con el ultimo mezclaria mercados.
    """
    odds.setdefault(market, {}).setdefault(outcome, {}).setdefault(book, price)


def _add_value(
    odds: Dict[str, Dict[str, Dict[str, float]]],
    family: str,
    value: Any,
    book: str,
    price: float,
) -> None:
    """Traduce un ``values[]`` de API-Football a la clave/resultado internos."""
    if family == "h2h":
        outcome = _OUTCOME_MAP.get(_norm(value))
        if outcome:
            _set_price(odds, "h2h", outcome, book, price)
        return

    if family in _TOTAL_FAMILIES:
        parsed = parse_total_value(value)
        if parsed:
            outcome, line = parsed
            # "10" y "10.0" deben caer en la MISMA clave.
            _set_price(odds, f"{family}:{canonical_line(line)}", outcome, book, price)
        return

    if family == "spread":
        handicap = parse_handicap_value(value)
        if handicap:
            outcome, line = handicap
            _set_price(odds, spread_market_key(line), outcome, book, price)
        return


def parse_fixture_odds(
    payload: Any,
    fixture: Mapping[str, Any],
    sport_label: Optional[str] = None,
) -> Optional[EventOdds]:
    """Convierte /odds + el partido de /fixtures en un ``EventOdds`` normalizado.

    Devuelve None si no hay cuotas utilizables de Pinnacle o 1xBet.
    """
    if not isinstance(payload, Mapping):
        return None

    response = payload.get("response")
    if isinstance(response, list):
        entry = response[0] if response else None
    else:
        entry = response
    if not isinstance(entry, Mapping):
        return None

    bookmakers = entry.get("bookmakers")
    if not isinstance(bookmakers, list):
        return None

    odds: Dict[str, Dict[str, Dict[str, float]]] = {}
    for bookmaker in bookmakers:
        if not isinstance(bookmaker, Mapping):
            continue
        book = normalize_book_name(bookmaker.get("name", ""))
        if book not in (config.REFERENCE_BOOK, config.EXECUTION_BOOK):
            continue
        bets = bookmaker.get("bets")
        if not isinstance(bets, list):
            continue
        for bet in bets:
            if not isinstance(bet, Mapping):
                continue
            family = classify_bet(bet.get("name"))
            if family is None:
                continue
            for value in bet.get("values") or []:
                if not isinstance(value, Mapping):
                    continue
                price = _as_price(value.get("odd"))
                if price is None:
                    continue
                _add_value(odds, family, value.get("value"), book, price)

    if not odds:
        return None

    home, away = fixture_names(fixture)
    if not home or not away:
        return None

    league = (fixture.get("league") or {}).get("name") or ""
    info = fixture.get("fixture") or {}

    return EventOdds(
        sport=sport_label or config.sport_label("futbol"),
        league=str(league),
        home=home,
        away=away,
        # UTC con offset de API-Football -> "YYYY-MM-DD HH:MM VET".
        start_time=timeutil.format_kickoff(fixture_start_time(fixture)),
        odds=odds,
        event_id=str(info.get("id") or ""),
        start_time_utc=fixture_start_time(fixture),
    )


# ---------------------------------------------------------------------------
# Presupuesto persistente (solo diario: el plan gratuito es por dia)
# ---------------------------------------------------------------------------
class ApiFootballBudget:
    """Contador de peticiones con rollover diario (00:00 local)."""

    def __init__(
        self,
        path: str | Path = config.APIFOOTBALL_USAGE_PATH,
        daily_limit: int = config.APIFOOTBALL_DAILY_LIMIT,
    ) -> None:
        self.path = Path(path)
        self.daily_limit = max(0, int(daily_limit))
        self.data = self._load()

    # -- internos -----------------------------------------------------------
    @staticmethod
    def _today() -> str:
        """Dia LOCAL del bot: el reinicio es a medianoche local."""
        return timeutil.day_key()

    def _defaults(self) -> Dict[str, Any]:
        return {
            "date": self._today(),
            "requests_today": 0,
            "total": 0,
            "last_request": None,
            "history": {},
        }

    def _load(self) -> Dict[str, Any]:
        data = self._defaults()
        raw = state_store.load_json("apifootball_usage", self.path, data)
        if not isinstance(raw, dict):
            return data
        data.update({key: raw.get(key, data[key]) for key in data})

        if data.get("date") != self._today():
            data["date"] = self._today()
            data["requests_today"] = 0

        data["requests_today"] = int(data.get("requests_today") or 0)
        data["total"] = int(data.get("total") or 0)
        if not isinstance(data.get("history"), dict):
            data["history"] = {}
        return data

    def _save(self) -> None:
        state_store.save_json("apifootball_usage", self.path, self.data)

    # -- API publica --------------------------------------------------------
    @property
    def used_today(self) -> int:
        return int(self.data["requests_today"])

    @property
    def remaining_today(self) -> int:
        return max(0, self.daily_limit - self.used_today)

    def status(self) -> Dict[str, Any]:
        return {
            "fecha": self.data["date"],
            "peticiones_hoy": self.used_today,
            "limite_diario": self.daily_limit,
            "restantes_hoy": self.remaining_today,
            "total_historico": int(self.data.get("total") or 0),
            "ultima_peticion": self.data.get("last_request"),
        }

    def check(self) -> None:
        """Lanza ApiFootballBudgetExceeded si ya no queda presupuesto hoy."""
        if self.remaining_today <= 0:
            raise ApiFootballBudgetExceeded(
                f"Limite diario de API-Football alcanzado ({self.used_today}/"
                f"{self.daily_limit}). Se reanuda manana."
            )

    def register(self) -> None:
        """Registra una peticion consumida (respuesta real del servidor)."""
        self.data["requests_today"] = self.used_today + 1
        self.data["total"] = int(self.data.get("total") or 0) + 1
        self.data["last_request"] = timeutil.local_stamp()
        self.data.setdefault("history", {})[self._today()] = self.used_today
        self._save()


# ---------------------------------------------------------------------------
# Cliente HTTP
# ---------------------------------------------------------------------------
class ApiFootballClient:
    """Cliente de API-Football v3 con pausa, presupuesto y tope por corrida."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        fixtures_path: Optional[str] = None,
        odds_path: Optional[str] = None,
        statistics_path: Optional[str] = None,
        timeout: Optional[int] = None,
        session: Optional[requests.Session] = None,
        budget: Optional[ApiFootballBudget] = None,
        calls_per_run: Optional[int] = None,
        pause: Optional[float] = None,
        rate_limit_per_minute: Optional[int] = None,
        rate_limit_window_seconds: Optional[float] = None,
        sleep: Optional[Any] = None,
        monotonic: Optional[Any] = None,
    ) -> None:
        self.api_key = (api_key if api_key is not None else config.APIFOOTBALL_API_KEY) or ""
        self.base_url = (base_url or config.APIFOOTBALL_BASE_URL).rstrip("/")
        self.fixtures_path = fixtures_path or config.APIFOOTBALL_FIXTURES_PATH
        self.odds_path = odds_path or config.APIFOOTBALL_ODDS_PATH
        self.statistics_path = (
            statistics_path or config.APIFOOTBALL_STATISTICS_PATH
        )
        self.timeout = int(timeout or config.REQUEST_TIMEOUT)
        self.session = session or requests.Session()
        self.budget = budget or ApiFootballBudget()
        # Una instancia = una ejecucion del bot: reparte el plan diario entre
        # las rondas (no se puede pedir mas de APIFOOTBALL_CALLS_PER_RUN cuotas
        # por corrida). ``calls`` cuenta solo /odds; ``requests`` todas.
        self.max_calls = (
            config.APIFOOTBALL_CALLS_PER_RUN
            if calls_per_run is None
            else max(0, int(calls_per_run))
        )
        self.calls = 0
        self.requests = 0
        # Pausa entre llamadas: el plan gratuito limita peticiones por minuto.
        self.pause = (
            config.APIFOOTBALL_PAUSE_SECONDS
            if pause is None
            else max(0.0, float(pause))
        )
        # Inyectable para los tests (evita dormir de verdad).
        self._sleep = sleep or time.sleep
        # Limite de peticiones por ventana movil (plan Free: 9/62 s).
        self.rate_limit_per_minute = (
            config.APIFOOTBALL_RATE_LIMIT_PER_MINUTE
            if rate_limit_per_minute is None
            else max(0, int(rate_limit_per_minute))
        )
        self.rate_limit_window_seconds = (
            config.APIFOOTBALL_RATE_LIMIT_WINDOW_SECONDS
            if rate_limit_window_seconds is None
            else max(1.0, float(rate_limit_window_seconds))
        )
        self._monotonic = monotonic or time.monotonic
        self._request_times: List[float] = []

    # -- configuracion ------------------------------------------------------
    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _headers(self) -> Dict[str, str]:
        # API-Football v3 autentica con la cabecera x-apisports-key.
        return {"x-apisports-key": self.api_key, "Accept": "application/json"}

    def _throttle(self) -> None:
        """Espera si en la ventana movil ya se hicieron las peticiones permitidas.

        El plan Free de API-Football acepta como maximo 10 peticiones/minuto.
        Para dejar margen se limitan a 9 peticiones cada 62 s: con la pausa de
        6.5 s el ritmo normal es seguro, y la ventana movil evita rafagas (cada
        429 consume cuota). No se cambia la pausa configurada.
        """
        limit = self.rate_limit_per_minute
        if limit <= 0:
            return
        window = self.rate_limit_window_seconds
        now = self._monotonic()
        self._request_times = [t for t in self._request_times if now - t < window]
        if len(self._request_times) >= limit:
            wait = window - (now - self._request_times[0]) + 0.25
            if wait > 0:
                logger.info(
                    "API-Football: limite de %d peticiones cada %.0fs alcanzado; "
                    "esperando %.1fs antes de la siguiente llamada.",
                    limit,
                    window,
                    wait,
                )
                self._sleep(wait)
                now = self._monotonic()
                self._request_times = [
                    t for t in self._request_times if now - t < window
                ]
        self._request_times.append(now)


    # -- HTTP ---------------------------------------------------------------
    def _request(self, path: str, params: Mapping[str, Any], pause: bool = True) -> Any:
        """GET con presupuesto, pausa y errores claros.

        El tope por corrida (``APIFOOTBALL_CALLS_PER_RUN``) se aplica solo a
        las consultas de cuotas, no a la de fixtures: lo controla
        :meth:`get_fixture_odds`.
        """
        self.budget.check()

        if pause and self.pause > 0:
            logger.debug(
                "API-Football: pausa de %.1fs antes de %s", self.pause, path
            )
            self._sleep(self.pause)

        # Ventana movil de 60 s: aunque la pausa sea corta, no se superan las
        # peticiones/minuto que permite el plan (10 en el Free).
        self._throttle()

        try:
            response = self.session.get(
                f"{self.base_url}{path}",
                params=dict(params),
                headers=self._headers(),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise ApiFootballError(f"Error de red en {path}: {exc}") from exc

        # Solo cuenta lo que ha llegado al servidor.
        self.budget.register()
        self.requests += 1

        status = getattr(response, "status_code", 0)
        if status in (401, 403):
            raise ApiFootballAuthError(
                f"API-Football rechazo la clave (HTTP {status}). Revisa "
                "APIFOOTBALL_API_KEY."
            )
        if status == 429:
            raise ApiFootballRateLimited(
                "API-Football devolvio 429 (limite de peticiones/minuto). "
                "Se aborta la fuente en esta corrida para no gastar cuota."
            )
        if status and not 200 <= status < 300:
            raise ApiFootballError(f"API-Football respondio HTTP {status}.")

        try:
            payload = response.json()
        except ValueError as exc:
            raise ApiFootballError(f"Respuesta no JSON de API-Football: {exc}") from exc

        # v3 devuelve HTTP 200 con los errores dentro del cuerpo.
        errors = payload.get("errors") if isinstance(payload, Mapping) else None
        if errors:
            message = (
                errors
                if isinstance(errors, str)
                else json.dumps(errors, ensure_ascii=False)
            )
            lowered = message.lower()
            if "token" in lowered or "key" in lowered or "subscription" in lowered:
                raise ApiFootballAuthError(f"API-Football: {message}")
            if "ratelimit" in lowered or "too many requests" in lowered:
                raise ApiFootballRateLimited(f"API-Football: {message}")
            if "request" in lowered or "limit" in lowered or "rate" in lowered:
                raise ApiFootballBudgetExceeded(f"API-Football: {message}")
            raise ApiFootballError(f"API-Football: {message}")

        return payload

    # -- datos --------------------------------------------------------------
    def get_fixtures(
        self,
        date_str: Optional[str] = None,
        status: Optional[str] = "NS",
    ) -> List[Dict[str, Any]]:
        """Partidos de una fecha (1 peticion).

        ``status="NS"`` deja solo los no jugados (escaneo normal). El
        auto-liquidador pasa ``status=None`` para recibir tambien los
        finalizados y los anulados.
        """
        date_str = date_str or timeutil.day_key()
        params: Dict[str, Any] = {"date": date_str, "timezone": "UTC"}
        if status:
            params["status"] = status
        payload = self._request(
            self.fixtures_path,
            params,
            pause=False,  # la primera llamada no necesita espera
        )
        fixtures = parse_fixtures(payload)
        logger.info(
            "API-Football: %d partidos para %s (status %s)",
            len(fixtures),
            date_str,
            status or "todos",
        )
        return fixtures

    def get_statistics(
        self, fixture_id: Any, half: bool = False
    ) -> List[Dict[str, Any]]:
        """Estadisticas de un partido (1 peticion).

        Con ``half=True`` la API devuelve tambien ``statistics_1h`` y
        ``statistics_2h`` de cada equipo, necesario para mercados de 1a parte.
        """
        params: Dict[str, Any] = {"fixture": fixture_id}
        if half:
            params["half"] = "true"
        payload = self._request(self.statistics_path, params)
        response = payload.get("response") if isinstance(payload, Mapping) else None
        if not isinstance(response, list):
            return []
        return [item for item in response if isinstance(item, Mapping)]

    def _odds_request(self, params: Mapping[str, Any]) -> Any:
        """Peticion de cuotas respetando el tope por corrida (CALLS_PER_RUN)."""
        if self.calls >= self.max_calls:
            raise ApiFootballBudgetExceeded(
                f"Tope de {self.max_calls} consultas de cuotas por ejecucion "
                "alcanzado (APIFOOTBALL_CALLS_PER_RUN)."
            )
        payload = self._request(self.odds_path, params)
        self.calls += 1
        return payload

    def get_fixture_odds(self, fixture: Mapping[str, Any]) -> Optional[EventOdds]:
        """Cuotas de un partido concreto (1 peticion) como EventOdds.

        ``/odds?fixture=<id>`` devuelve todas las casas de ese partido en una
        sola respuesta y no usa el parametro ``page``, asi que el plan Free no
        topa con su limite de 3 paginas. Es la via que usa el escaneo.
        """
        fixture_id = ((fixture.get("fixture") or {}).get("id"))
        if fixture_id in (None, ""):
            return None
        payload = self._odds_request({"fixture": fixture_id})
        return parse_fixture_odds(payload, fixture, config.sport_label("futbol"))

    def get_usable_events(
        self, date_str: Optional[str] = None, max_events: Optional[int] = None
    ) -> List[EventOdds]:
        """Partidos proximos con cuotas de Pinnacle Y 1xBet, ya normalizados.

        Gasta 1 peticion de /fixtures + 1 de /odds?fixture=<id> por partido,
        sin pasar de ``APIFOOTBALL_CALLS_PER_RUN`` consultas de cuotas ni del
        presupuesto diario. Los partidos se ordenan por hora de inicio y, si
        los que quedan hoy no llenan el tope, se completa con los de manana.

        No usa /odds?date&page=N: en el plan Free ``page`` tiene un maximo de 3
        y la paginacion dejaria fuera la mayor parte de la jornada.
        """
        date_str = date_str or timeutil.day_key()

        # Tope por corrida ya consumido (p. ej. si se reutiliza el cliente).
        capacity = max(0, self.max_calls - self.calls)
        if capacity == 0:
            logger.info(
                "API-Football: tope de %d consultas de cuotas por corrida ya alcanzado.",
                self.max_calls,
            )
            return []

        # 1) Indice de partidos Pre-Game del dia, sin ids repetidos.
        candidates: List[Dict[str, Any]] = []
        seen_fixture_ids: set[str] = set()

        def add_fixtures(items: List[Dict[str, Any]]) -> None:
            for item in items:
                if not fixture_is_pregame(item):
                    continue
                fixture_id = str((item.get("fixture") or {}).get("id") or "")
                if not fixture_id or fixture_id in seen_fixture_ids:
                    continue
                seen_fixture_ids.add(fixture_id)
                candidates.append(item)

        add_fixtures(self.get_fixtures(date_str))

        # 2) Si hoy quedan pocos partidos para llenar la corrida, se usa manana.
        if len(candidates) < capacity and self.budget.remaining_today > 1:
            tomorrow = next_day_key(date_str)
            if tomorrow != date_str:
                try:
                    add_fixtures(self.get_fixtures(tomorrow))
                except ApiFootballBudgetExceeded as exc:
                    logger.info(
                        "API-Football: sin presupuesto para consultar el %s: %s",
                        tomorrow,
                        exc,
                    )
                except ApiFootballAuthError:
                    raise
                except ApiFootballRateLimited:
                    raise
                except ApiFootballError as exc:
                    logger.warning(
                        "API-Football: no se pudo leer el %s: %s", tomorrow, exc
                    )

        if not candidates:
            logger.info("API-Football: sin partidos Pre-Game para %s.", date_str)
            return []

        # Los mas proximos primero: el plan alcanza para los primeros del tope.
        candidates.sort(key=fixture_sort_key)

        # 3) Una peticion /odds?fixture=<id> por partido hasta el tope.
        events: List[EventOdds] = []
        seen_events: set[str] = set()
        consultados = 0
        for fixture in candidates[:capacity]:
            consultados += 1
            try:
                event = self.get_fixture_odds(fixture)
            except ApiFootballBudgetExceeded as exc:
                logger.info("API-Football: se corta el escaneo de cuotas: %s", exc)
                break
            except ApiFootballAuthError:
                raise
            except ApiFootballRateLimited:
                raise
            except ApiFootballError as exc:
                home, away = fixture_names(fixture)
                logger.warning(
                    "API-Football: cuotas de %s vs %s no disponibles: %s",
                    home,
                    away,
                    exc,
                )
                continue

            if event is None:
                fixture_id = str((fixture.get("fixture") or {}).get("id") or "")
                logger.debug("API-Football: %s sin mercados validos", fixture_id)
                continue
            if not event.has_any_market():
                logger.debug(
                    "API-Football: %s descartado (faltan cuotas de Pinnacle o 1xBet)",
                    event.label,
                )
                continue
            if event.event_id in seen_events:
                continue
            seen_events.add(event.event_id)
            events.append(event)

            if max_events is not None and len(events) >= max_events:
                logger.info(
                    "API-Football: alcanzado el maximo de %d eventos por corrida.",
                    max_events,
                )
                break

        logger.info(
            "API-Football: %d eventos utilizables de %d partidos consultados "
            "(%d Pre-Game, %d cuotas esta corrida, %d peticiones restantes hoy)",
            len(events),
            consultados,
            len(candidates),
            self.calls,
            self.budget.remaining_today,
        )
        return events

    def usage(self) -> Dict[str, Any]:
        """Presupuesto persistido + consumo de cuotas de esta ejecucion."""
        data: Dict[str, Any] = dict(self.budget.status())
        data["cuotas_corrida"] = self.calls
        data["tope_cuotas_corrida"] = self.max_calls
        data["peticiones_corrida"] = self.requests
        return data


# ---------------------------------------------------------------------------
# Autotest:  python3 api_football_client.py
# ---------------------------------------------------------------------------
class _FakeResponse:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self) -> Any:
        return self._payload


class _FakeClock:
    """Reloj monotono falso para probar el limitador sin esperar de verdad."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _FakeSession:
    """Sesion falsa que devuelve respuestas en orden y guarda las peticiones."""

    def __init__(self, responses: List[_FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def get(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
    ) -> _FakeResponse:
        self.calls.append(
            {"url": url, "params": dict(params or {}), "headers": dict(headers or {})}
        )
        if not self.responses:
            raise AssertionError("la sesion falsa se quedo sin respuestas")
        return self.responses.pop(0)


def _demo_fixtures_payload() -> Dict[str, Any]:
    return {
        "get": "fixtures",
        "results": 2,
        "response": [
            {
                "fixture": {
                    "id": 1001,
                    "date": "2026-01-15T20:00:00+00:00",
                    "status": {"short": "NS", "long": "Not Started"},
                },
                "league": {"id": 39, "name": "Premier League"},
                "teams": {
                    "home": {"id": 42, "name": "Arsenal"},
                    "away": {"id": 49, "name": "Chelsea"},
                },
            },
            {
                "fixture": {
                    "id": 1002,
                    "date": "2026-01-15T18:30:00+00:00",
                    "status": {"short": "NS"},
                },
                "league": {"id": 78, "name": "Bundesliga"},
                "teams": {
                    "home": {"id": 157, "name": "Bayern Munich"},
                    "away": {"id": 165, "name": "Borussia Dortmund"},
                },
            },
        ],
    }


def _demo_tomorrow_fixtures_payload() -> Dict[str, Any]:
    """Partido Pre-Game del dia siguiente (id 1003) para probar el fallback."""
    return {
        "get": "fixtures",
        "results": 1,
        "response": [
            {
                "fixture": {
                    "id": 1003,
                    "date": "2026-01-16T12:00:00+00:00",
                    "status": {"short": "NS"},
                },
                "league": {"id": 140, "name": "La Liga"},
                "teams": {
                    "home": {"id": 541, "name": "Real Madrid"},
                    "away": {"id": 529, "name": "Barcelona"},
                },
            }
        ],
    }


def _demo_odds_payload() -> Dict[str, Any]:
    return {
        "get": "odds",
        "results": 1,
        "response": [
            {
                "league": {"id": 39, "name": "Premier League"},
                "fixture": {"id": 1001, "date": "2026-01-15T20:00:00+00:00"},
                "bookmakers": [
                    {
                        "id": 4,
                        "name": "Pinnacle",
                        "bets": [
                            {
                                "id": 1,
                                "name": "Match Winner",
                                "values": [
                                    {"value": "Home", "odd": "2.00"},
                                    {"value": "Draw", "odd": "3.50"},
                                    {"value": "Away", "odd": "4.20"},
                                ],
                            },
                            {
                                "id": 5,
                                "name": "Goals Over/Under",
                                "values": [
                                    {"value": "Over 2.5", "odd": "1.95"},
                                    {"value": "Under 2.5", "odd": "1.90"},
                                    {"value": "Over 3.5", "odd": "2.80"},
                                    {"value": "Under 3.5", "odd": "1.45"},
                                ],
                            },
                            {
                                "id": 33,
                                "name": "Asian Handicap",
                                "values": [
                                    # Convencion real: mismo numero en los dos lados.
                                    {"value": "Home -1.5", "odd": "2.30"},
                                    {"value": "Away -1.5", "odd": "1.60"},
                                ],
                            },
                            {
                                "id": 45,
                                "name": "Corners Over Under",
                                "values": [
                                    {"value": "Over 9.5", "odd": "1.90"},
                                    {"value": "Under 9.5", "odd": "1.90"},
                                ],
                            },
                            # Ruido que debe descartarse.
                            {
                                "id": 6,
                                "name": "Goals Over/Under First Half",
                                "values": [{"value": "Over 1.5", "odd": "1.80"}],
                            },
                            {
                                "id": 9,
                                "name": "Handicap Result",
                                "values": [
                                    {"value": "Home -1.5", "odd": "2.10"},
                                    {"value": "Draw -1.5", "odd": "4.00"},
                                ],
                            },
                            {
                                "id": 8,
                                "name": "Both Teams Score",
                                "values": [
                                    {"value": "Yes", "odd": "1.75"},
                                    {"value": "No", "odd": "2.05"},
                                ],
                            },
                        ],
                    },
                    {
                        "id": 8,
                        "name": "1xBet",
                        "bets": [
                            {
                                "id": 1,
                                "name": "Match Winner",
                                "values": [
                                    {"value": "Home", "odd": "2.25"},
                                    {"value": "Draw", "odd": "3.40"},
                                    {"value": "Away", "odd": "4.00"},
                                ],
                            },
                            {
                                "id": 5,
                                "name": "Goals Over/Under",
                                "values": [
                                    {"value": "Over 2.5", "odd": "2.10"},
                                    {"value": "Under 2.5", "odd": "1.80"},
                                    {"value": "Over 3.5", "odd": "2.95"},
                                    {"value": "Under 3.5", "odd": "1.40"},
                                ],
                            },
                            {
                                "id": 33,
                                "name": "Asian Handicap",
                                "values": [
                                    {"value": "Home -1.5", "odd": "2.60"},
                                    {"value": "Away -1.5", "odd": "1.52"},
                                ],
                            },
                        ],
                    },
                    {
                        # Casa que no nos interesa: debe ignorarse entera.
                        "id": 999,
                        "name": "Bet365",
                        "bets": [
                            {
                                "id": 1,
                                "name": "Match Winner",
                                "values": [
                                    {"value": "Home", "odd": "1.90"},
                                    {"value": "Draw", "odd": "3.60"},
                                    {"value": "Away", "odd": "4.50"},
                                ],
                            }
                        ],
                    },
                ],
            }
        ],
    }


def _demo_odds_payload_for(fixture_id: int) -> Dict[str, Any]:
    """Copia del payload de /odds con el id de partido indicado."""
    payload = json.loads(json.dumps(_demo_odds_payload()))
    payload["response"][0]["fixture"]["id"] = fixture_id
    return payload


def _selftest() -> None:
    # 1) /fixtures: parseo, filtro Pre-Game y nombres.
    fixtures = parse_fixtures(_demo_fixtures_payload())
    assert len(fixtures) == 2, len(fixtures)
    assert fixture_names(fixtures[0]) == ("Arsenal", "Chelsea")
    assert fixture_is_pregame(fixtures[0])
    assert fixture_start_time(fixtures[1]) == "2026-01-15T18:30:00+00:00"
    assert parse_fixtures({"response": None}) == []
    assert parse_fixtures([1, 2, 3]) == []

    # 2) /odds: mercados, lineas y emparejamiento por familia:linea.
    event = parse_fixture_odds(_demo_odds_payload(), fixtures[0], "Fútbol")
    assert event is not None
    assert event.label == "Arsenal vs Chelsea"
    assert event.league == "Premier League"
    assert event.event_id == "1001"
    assert event.start_time.endswith(timeutil.LABEL), event.start_time

    assert event.prices("pinnacle", "h2h") == {"HOME": 2.00, "DRAW": 3.50, "AWAY": 4.20}
    assert event.prices("1xbet", "h2h") == {"HOME": 2.25, "DRAW": 3.40, "AWAY": 4.00}
    # Bet365 (1.90/3.60/4.50) no debe colarse en ninguna casa.
    assert event.prices("bet365", "h2h") == {}
    assert all(
        "bet365" not in books
        for outcomes in event.odds.values()
        for books in outcomes.values()
    )
    # Pinnacle conserva sus cuotas (2.00), no las de Bet365 (1.90).
    assert event.prices("pinnacle", "h2h")["HOME"] == 2.00

    assert event.prices("pinnacle", "total_goals:2.5") == {"OVER": 1.95, "UNDER": 1.90}
    assert event.prices("1xbet", "total_goals:2.5") == {"OVER": 2.10, "UNDER": 1.80}
    assert event.prices("pinnacle", "total_goals:3.5") == {"OVER": 2.80, "UNDER": 1.45}

    # Handicap: "Home -1.5" y "Away -1.5" (mismo numero) forman un mercado.
    assert event.prices("pinnacle", "spread:-1.5") == {"HOME": 2.30, "AWAY": 1.60}
    assert event.prices("1xbet", "spread:-1.5") == {"HOME": 2.60, "AWAY": 1.52}

    # Corners solo existe en Pinnacle -> el mercado no es utilizable.
    assert event.prices("pinnacle", "total_corners:9.5")
    assert event.prices("1xbet", "total_corners:9.5") == {}
    assert not event.has_both_books("total_corners:9.5")

    # Ruido descartado: 1a parte, Handicap Result y Both Teams Score.
    assert "total_goals_h1:1.5" not in event.odds
    assert not any("both" in key for key in event.odds)
    assert "spread:-1.5" in event.odds and len(event.odds) == 5, sorted(event.odds)

    assert event.has_both_books("h2h") and event.has_any_market()
    assert event.markets()[0] == "h2h"

    # 3) Clasificador y valores (nombres reales de API-Football).
    assert classify_bet("Match Winner") == "h2h"
    assert classify_bet("1x2") == "h2h"
    assert classify_bet("Goals Over/Under") == "total_goals"
    assert classify_bet("Asian Handicap") == "spread"
    assert classify_bet("Corners Over Under") == "total_corners"
    assert classify_bet("Cards Over/Under") == "total_cards"
    assert classify_bet("Goals Over/Under First Half") is None
    assert classify_bet("Handicap Result") is None
    assert classify_bet("Both Teams Score") is None
    assert classify_bet("") is None
    # Ambitos que NO son partido completo (el error mas caro posible):
    assert classify_bet("Corners 1x2") is None, "corners 1x2 no es el 1X2 del partido"
    assert classify_bet("Home Corners Over/Under") is None, "corners solo del local"
    assert classify_bet("Away Corners Over/Under") is None, "corners solo del visitante"
    assert classify_bet("Corners Asian Handicap") is None
    assert classify_bet("Cards Asian Handicap") is None
    assert classify_bet("Total - Home") is None
    assert classify_bet("Total - Away") is None
    assert classify_bet("Second Half Winner") is None
    assert classify_bet("First Half Winner") is None
    assert classify_bet("HT/FT Double") is None
    assert classify_bet("Asian Handicap First Half") is None
    assert classify_bet("Team To Score First") is None

    assert parse_total_value("Over 2.5") == ("OVER", "2.5")
    assert parse_total_value("UNDER 10") == ("UNDER", "10")
    assert parse_total_value("Over 2/2.5") is None
    assert parse_total_value("Over") is None
    assert parse_handicap_value("Home -1.5") == ("HOME", "-1.5")
    assert parse_handicap_value("Away +1.5") == ("AWAY", "+1.5")
    assert parse_handicap_value("Draw 0") is None
    assert spread_market_key("-1.5") == "spread:-1.5"
    assert spread_market_key("-0.75") == "spread:-0.75"
    assert spread_market_key("+0.5") == "spread:0.5"
    # API-Football mezcla formatos: "10" / "10.0" y "+0" / "-0" deben coincidir.
    assert canonical_line("10") == canonical_line("10.0") == "10"
    assert canonical_line("2.50") == canonical_line("2.5") == "2.5"
    assert canonical_line("-0") == canonical_line("0.0") == "0"
    assert canonical_line("2.25") == "2.25"
    assert canonical_line("") == ""
    # "Home +0" y "Away +0" son el mismo mercado (no se invierte el signo).
    assert spread_market_key("+0") == spread_market_key("-0") == "spread:0"

    # Misma linea escrita distinto en cada casa -> un solo mercado emparejado.
    mixed = {
        "response": [
            {
                "bookmakers": [
                    {
                        "name": "Pinnacle",
                        "bets": [
                            {"name": "Corners Over Under", "values": [
                                {"value": "Over 10", "odd": "1.95"},
                                {"value": "Under 10", "odd": "1.85"},
                            ]},
                            {"name": "Match Winner", "values": [
                                {"value": "Home", "odd": "2.10"},
                                {"value": "Draw", "odd": "3.30"},
                                {"value": "Away", "odd": "3.60"},
                            ]},
                        ],
                    },
                    {
                        "name": "1xBet",
                        "bets": [
                            {"name": "Corners Over Under", "values": [
                                {"value": "Over 10.0", "odd": "2.15"},
                                {"value": "Under 10.0", "odd": "1.70"},
                            ]},
                            {"name": "Match Winner", "values": [
                                {"value": "Home", "odd": "2.30"},
                                {"value": "Draw", "odd": "3.20"},
                                {"value": "Away", "odd": "3.40"},
                            ]},
                            # Ruido de otro ambito: no debe contaminar nada.
                            {"name": "Corners 1x2", "values": [
                                {"value": "Home", "odd": "99.0"},
                                {"value": "Draw", "odd": "98.0"},
                                {"value": "Away", "odd": "97.0"},
                            ]},
                            {"name": "Home Corners Over/Under", "values": [
                                {"value": "Over 5.5", "odd": "1.15"},
                                {"value": "Under 5.5", "odd": "5.40"},
                            ]},
                            {"name": "Corners Asian Handicap", "values": [
                                {"value": "Home -1", "odd": "1.11"},
                                {"value": "Away -1", "odd": "6.10"},
                            ]},
                        ],
                    },
                ]
            }
        ]
    }
    mixed_event = parse_fixture_odds(mixed, fixtures[0], "Fútbol")
    assert mixed_event is not None
    assert "total_corners:10" in mixed_event.odds, sorted(mixed_event.odds)
    assert mixed_event.prices("pinnacle", "total_corners:10") == {"OVER": 1.95, "UNDER": 1.85}
    assert mixed_event.prices("1xbet", "total_corners:10") == {"OVER": 2.15, "UNDER": 1.70}
    assert mixed_event.has_both_books("total_corners:10")
    # El ruido de otro ambito no aparece en ningun mercado.
    assert mixed_event.prices("1xbet", "h2h") == {"HOME": 2.30, "DRAW": 3.20, "AWAY": 3.40}
    assert sorted(mixed_event.odds) == ["h2h", "total_corners:10"], sorted(mixed_event.odds)

    # 4) El motor de valor acepta el evento tal cual (integración real).
    import math_engine

    opportunities = math_engine.evaluate_market(
        pinnacle_prices=event.prices("pinnacle", "h2h"),
        xbet_prices=event.prices("1xbet", "h2h"),
        bankroll=500,
        market_key="h2h",
    )
    assert [op.outcome for op in opportunities] == ["HOME"], [
        op.outcome for op in opportunities
    ]
    assert abs(opportunities[0].ev_percent - 9.88) < 0.05, opportunities[0].ev_percent

    # 5) Descubrimiento partido a partido (sin /odds?date) y presupuesto.
    import os
    import tempfile

    handle, tmp_path = tempfile.mkstemp(suffix=".json")
    os.close(handle)
    os.unlink(tmp_path)
    handle2, tmp_path2 = tempfile.mkstemp(suffix=".json")
    os.close(handle2)
    os.unlink(tmp_path2)
    try:
        sleeps: List[float] = []
        budget = ApiFootballBudget(tmp_path, daily_limit=10)
        session = _FakeSession(
            [
                _FakeResponse(200, _demo_fixtures_payload()),
                _FakeResponse(200, _demo_odds_payload_for(1002)),
                _FakeResponse(200, _demo_odds_payload_for(1001)),
            ]
        )
        client = ApiFootballClient(
            api_key="clave-de-prueba",
            session=session,
            budget=budget,
            calls_per_run=2,
            pause=1.5,
            sleep=sleeps.append,
        )
        assert client.configured
        events = client.get_usable_events("2026-01-15")
        # 1 peticion /fixtures + 1 /odds?fixture=<id> por partido, ordenados
        # por hora de inicio (1002 empieza antes que 1001).
        assert [event.event_id for event in events] == ["1002", "1001"], [
            event.event_id for event in events
        ]
        assert [event.label for event in events] == [
            "Bayern Munich vs Borussia Dortmund",
            "Arsenal vs Chelsea",
        ]
        assert client.calls == 2, client.calls
        assert client.requests == 3, client.requests
        assert budget.used_today == 3 and budget.remaining_today == 7
        assert session.calls[0]["params"]["date"] == "2026-01-15"
        assert session.calls[0]["params"]["status"] == "NS"
        assert session.calls[1]["params"] == {"fixture": 1002}
        assert session.calls[2]["params"] == {"fixture": 1001}
        assert all("page" not in call["params"] for call in session.calls)
        assert session.calls[0]["headers"]["x-apisports-key"] == "clave-de-prueba"
        # Pausa solo antes de cada consulta de cuotas (fixtures no espera).
        assert sleeps == [1.5, 1.5], sleeps

        usage = client.usage()
        assert usage["cuotas_corrida"] == 2 and usage["tope_cuotas_corrida"] == 2
        assert usage["peticiones_hoy"] == 3 and usage["limite_diario"] == 10
        assert usage["peticiones_corrida"] == 3

        # El contador persiste en disco y lo relee otra instancia.
        assert ApiFootballBudget(tmp_path, daily_limit=10).used_today == 3

        # Tope por corrida: con calls_per_run=1 solo consulta el mas proximo.
        budget_b = ApiFootballBudget(tmp_path2, daily_limit=90)
        session_b = _FakeSession(
            [
                _FakeResponse(200, _demo_fixtures_payload()),
                _FakeResponse(200, _demo_odds_payload_for(1002)),
            ]
        )
        client_b = ApiFootballClient(
            api_key="clave",
            session=session_b,
            budget=budget_b,
            calls_per_run=1,
            pause=0,
            sleep=sleeps.append,
        )
        events_b = client_b.get_usable_events("2026-01-15")
        assert [event.event_id for event in events_b] == ["1002"]
        assert client_b.calls == 1
        assert len(session_b.calls) == 2, len(session_b.calls)  # fixtures + 1 cuota
        assert session_b.responses == [], "no deberia consultar un segundo partido"

        # Fallback a manana: hoy solo hay 2 partidos y el tope es 3; se pide
        # /fixtures del dia siguiente y se completa hasta 3 cuotas.
        budget_c = ApiFootballBudget(tmp_path, daily_limit=10)  # quedan 7
        session_c = _FakeSession(
            [
                _FakeResponse(200, _demo_fixtures_payload()),
                _FakeResponse(200, _demo_tomorrow_fixtures_payload()),
                _FakeResponse(200, _demo_odds_payload_for(1002)),
                _FakeResponse(200, _demo_odds_payload_for(1001)),
                _FakeResponse(200, _demo_odds_payload_for(1003)),
            ]
        )
        client_c = ApiFootballClient(
            api_key="clave",
            session=session_c,
            budget=budget_c,
            calls_per_run=3,
            pause=0,
            sleep=sleeps.append,
        )
        events_c = client_c.get_usable_events("2026-01-15")
        assert [event.event_id for event in events_c] == ["1002", "1001", "1003"], [
            event.event_id for event in events_c
        ]
        assert client_c.calls == 3
        assert session_c.calls[0]["params"]["date"] == "2026-01-15"
        assert session_c.calls[1]["params"]["date"] == "2026-01-16"
        assert session_c.calls[2]["params"] == {"fixture": 1002}
        assert session_c.calls[3]["params"] == {"fixture": 1001}
        assert session_c.calls[4]["params"] == {"fixture": 1003}
        assert all("page" not in call["params"] for call in session_c.calls)

        # Presupuesto diario agotado: se detiene sin gastar nada.
        agotado = ApiFootballBudget(tmp_path2, daily_limit=2)
        assert agotado.remaining_today == 0
        client2 = ApiFootballClient(
            api_key="clave",
            session=_FakeSession([_FakeResponse(200, _demo_fixtures_payload())]),
            budget=agotado,
            calls_per_run=5,
            pause=0,
            sleep=sleeps.append,
        )
        try:
            client2.get_usable_events("2026-01-15")
        except ApiFootballBudgetExceeded as exc:
            assert "Limite diario" in str(exc), exc
        else:  # pragma: no cover
            raise AssertionError("el presupuesto agotado no detuvo la consulta")

        # Clave invalida (401) -> ApiFootballAuthError, no un error generico.
        client3 = ApiFootballClient(
            api_key="mala",
            session=_FakeSession([_FakeResponse(401, {"errors": {"token": "invalid"}})]),
            budget=ApiFootballBudget(tmp_path2, daily_limit=90),
            pause=0,
            sleep=sleeps.append,
        )
        try:
            client3.get_fixtures("2026-01-15")
        except ApiFootballAuthError:
            pass
        else:  # pragma: no cover
            raise AssertionError("un 401 debe ser ApiFootballAuthError")

        # HTTP 200 con errors en el cuerpo (formato habitual de v3).
        client4 = ApiFootballClient(
            api_key="clave",
            session=_FakeSession(
                [_FakeResponse(200, {"errors": {"requests": "You have reached the limit"}})]
            ),
            budget=ApiFootballBudget(tmp_path2, daily_limit=90),
            pause=0,
            sleep=sleeps.append,
        )
        try:
            client4.get_fixtures("2026-01-15")
        except ApiFootballBudgetExceeded as exc:
            assert "limit" in str(exc).lower(), exc
        else:  # pragma: no cover
            raise AssertionError("errors.requests debe ser presupuesto agotado")
        # 6) Limitador 9/62 s: con rate_limit=2 la tercera llamada espera.
        clock = _FakeClock()
        limit_sleeps: List[float] = []

        def fake_sleep(seconds: float) -> None:
            limit_sleeps.append(seconds)
            clock.now += seconds

        client5 = ApiFootballClient(
            api_key="clave",
            session=_FakeSession(
                [
                    _FakeResponse(200, _demo_fixtures_payload()),
                    _FakeResponse(200, _demo_odds_payload_for(1002)),
                    _FakeResponse(200, _demo_odds_payload_for(1001)),
                ]
            ),
            budget=ApiFootballBudget(tmp_path, daily_limit=90),
            calls_per_run=2,
            pause=0,
            rate_limit_per_minute=2,
            sleep=fake_sleep,
            monotonic=clock,
        )
        assert len(client5.get_usable_events("2026-01-15")) == 2
        assert limit_sleeps and limit_sleeps[0] >= 60.0, limit_sleeps
        assert client5.requests == 3, client5.requests

        # 429 -> ApiFootballRateLimited (se aborta sin seguir machacando).
        client6 = ApiFootballClient(
            api_key="clave",
            session=_FakeSession(
                [_FakeResponse(429, {"errors": {"rateLimit": "Too many"}})]
            ),
            budget=ApiFootballBudget(tmp_path, daily_limit=90),
            pause=0,
            rate_limit_per_minute=0,
            sleep=limit_sleeps.append,
        )
        try:
            client6.get_fixtures("2026-01-15")
        except ApiFootballRateLimited:
            pass
        else:  # pragma: no cover
            raise AssertionError("un 429 debe ser ApiFootballRateLimited")
    finally:
        for path in (tmp_path, tmp_path2):
            try:
                os.unlink(path)
            except OSError:
                pass

    print("api_football_client: todos los tests OK")
    print(
        f"  Mercados del evento: {', '.join(event.markets())} "
        f"({len(event.odds)} en total)"
    )
    print(f"  Pre-Game en el indice: {len(fixtures)} partidos de ejemplo")
    print(
        "  Descubrimiento: 1 peticion /fixtures por dia + 1 /odds?fixture=<id> "
        "por partido (sin paginar; tope 3 por corrida en la prueba)"
    )


if __name__ == "__main__":  # pragma: no cover
    _selftest()
