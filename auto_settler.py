"""
auto_settler.py
===============
Auto-liquidacion de apuestas PENDIENTES para paper trading con API-Football.

Flujo:
    1. Lee de SQLite las senales ``PENDIENTE`` cuyo partido ya deberia haber
       terminado (``AUTO_SETTLE_MIN_HOURS`` desde ``inicio`` o fecha anterior).
    2. Agrupa las consultas por fecha UTC y pide UNA sola vez
       ``GET /fixtures?date=YYYY-MM-DD`` por dia. Nunca usa ``search`` (v3 no lo
       acepta en /fixtures).
    3. Empareja los equipos con ambos lados normalizados (sin sufijos como W,
       FC, PR o SP), de modo que "Inter Milano" no pueda confundirse con
       "Inter Wanica".
    4. Liquida con el marcador final los mercados de resultado, goles,
       ambos marcan y handicap asiatico. Para corners/tarjetas pide
       ``GET /fixtures/statistics?fixture=...`` (con ``half=true`` para 1a
       parte) y usa ``statistics`` o ``statistics_1h`` de los dos equipos.
    5. Estados no finalizados (NS, 1H, HT, 2H, ...) se dejan PENDIENTE; los
       anulados (PST, CANC, ABD) pasan a NULA.

Todas las peticiones usan ``ApiFootballClient``, por lo que se registran en
``ApiFootballBudget`` (data/apifootball_usage.json) y respetan el limitador de
ritmo del plan Free (9 peticiones cada 62 s).

Autotest:  python3 auto_settler.py
"""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import config
import timeutil
from api_football_client import (
    ApiFootballAuthError,
    ApiFootballBudgetExceeded,
    ApiFootballClient,
    ApiFootballError,
    ApiFootballRateLimited,
)
from database import SignalDB
from team_names import (
    fixture_team_names,
    find_fixture,
    normalize_team_name,
    plain_text,
    teams_match,
)

logger = logging.getLogger(__name__)

FINAL_STATUSES = {"FT", "AET", "PEN"}
VOID_STATUSES = {"PST", "CANC", "ABD"}
LIVE_OR_PENDING_STATUSES = {
    "", "NS", "TBD", "1H", "HT", "2H", "ET", "BT", "P", "SUSP", "INT", "LIVE",
}

_DRAW_NAMES = {"empate", "draw", "x"}

# ---------------------------------------------------------------------------
# Fechas y vencimiento
# ---------------------------------------------------------------------------
def parse_datetime(value: Any) -> Optional[datetime]:
    """Interpreta ``inicio`` (local con etiqueta) o ISO UTC con zona."""
    text = str(value or "").strip()
    if not text:
        return None
    moment = timeutil.parse_moment(text)
    if moment is not None:
        return moment.astimezone(config.TIMEZONE)
    match = re.match(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})", text)
    if not match:
        return None
    try:
        naive = datetime.strptime(
            f"{match.group(1)} {match.group(2)}", "%Y-%m-%d %H:%M"
        )
    except ValueError:
        return None
    return naive.replace(tzinfo=config.TIMEZONE)


def signal_start(row: Dict[str, Any]) -> Optional[datetime]:
    return parse_datetime(row.get("inicio")) or parse_datetime(row.get("fecha"))


def signal_api_date(row: Dict[str, Any]) -> Optional[str]:
    """Fecha UTC que hay que consultar en /fixtures (la API usa UTC)."""
    start = signal_start(row)
    if start is None:
        return None
    return start.astimezone(timezone.utc).date().isoformat()


def is_due(row: Dict[str, Any], now: datetime, min_hours: float) -> bool:
    start = signal_start(row)
    if start is None:
        return False
    return (now - start) >= timedelta(hours=min_hours) or start.date() < now.date()


def offset_day_key(date_str: str, days: int) -> str:
    """``YYYY-MM-DD`` desplazado ``days`` dias (para buscar en UTC vecino)."""
    try:
        return (datetime.fromisoformat(date_str) + timedelta(days=days)).date().isoformat()
    except ValueError:
        return date_str


# ---------------------------------------------------------------------------
# Liquidacion de mercados
# ---------------------------------------------------------------------------
def split_line(line: float) -> List[float]:
    """Divide lineas .25/.75 en sus dos mitades (asiaticas)."""
    fraction = abs(line - math.floor(line))
    if abs(fraction - 0.25) < 1e-9 or abs(fraction - 0.75) < 1e-9:
        return [round(line - 0.25, 2), round(line + 0.25, 2)]
    return [float(line)]


def aggregate_profit(
    outcomes: List[str], odds: float, stake: float
) -> Tuple[str, float]:
    """Convierte resultados por tramo (win/loss/push) en estado + ganancia."""
    if not outcomes:
        return "NULA", 0.0
    leg_stake = float(stake) / len(outcomes)
    profit = 0.0
    for outcome in outcomes:
        if outcome == "win":
            profit += leg_stake * (float(odds) - 1.0)
        elif outcome == "loss":
            profit -= leg_stake
    profit = round(profit, 2)
    if abs(profit) < 0.005:
        return "NULA", 0.0
    return ("GANADA" if profit > 0 else "PERDIDA"), profit


def settle_total(
    total: float, line: float, side: str, odds: float, stake: float
) -> Tuple[str, float]:
    """Over/Under con push en lineas enteras y mitades en .25/.75."""
    outcomes: List[str] = []
    for leg in split_line(line):
        if side == "OVER":
            outcomes.append("win" if total > leg else "loss" if total < leg else "push")
        else:
            outcomes.append("win" if total < leg else "loss" if total > leg else "push")
    return aggregate_profit(outcomes, odds, stake)


def settle_handicap(
    home_goals: int,
    away_goals: int,
    line: float,
    side: str,
    odds: float,
    stake: float,
) -> Tuple[str, float]:
    """Handicap asiatico; ``line`` es el handicap del lado apostado."""
    outcomes: List[str] = []
    for leg in split_line(line):
        if side == "HOME":
            margin = (home_goals + leg) - away_goals
        else:
            margin = (away_goals + leg) - home_goals
        outcomes.append("win" if margin > 0 else "loss" if margin < 0 else "push")
    return aggregate_profit(outcomes, odds, stake)


def _settled_binary(won: bool, odds: float, stake: float) -> Tuple[str, float]:
    if won:
        return "GANADA", round(float(stake) * (float(odds) - 1.0), 2)
    return "PERDIDA", round(-float(stake), 2)


def settle_result_with_teams(
    home_goals: int,
    away_goals: int,
    selection: str,
    fixture_home: str,
    fixture_away: str,
    odds: float,
    stake: float,
) -> Optional[Tuple[str, float]]:
    """1X2 resolviendo el nombre del equipo contra el fixture."""
    selection_norm = normalize_team_name(selection)
    if selection_norm in _DRAW_NAMES or plain_text(selection) in _DRAW_NAMES:
        return _settled_binary(home_goals == away_goals, odds, stake)
    if selection_norm in {"local", "home"}:
        return _settled_binary(home_goals > away_goals, odds, stake)
    if selection_norm in {"visitante", "away"}:
        return _settled_binary(away_goals > home_goals, odds, stake)
    if selection_norm == normalize_team_name(fixture_home):
        return _settled_binary(home_goals > away_goals, odds, stake)
    if selection_norm == normalize_team_name(fixture_away):
        return _settled_binary(away_goals > home_goals, odds, stake)
    return None


def settle_btts(
    home_goals: int, away_goals: int, side: str, odds: float, stake: float
) -> Tuple[str, float]:
    both_scored = home_goals > 0 and away_goals > 0
    won = both_scored if side == "YES" else not both_scored
    return _settled_binary(won, odds, stake)



def parse_market(label: Any) -> Optional[Dict[str, Any]]:
    """Traduce la etiqueta de SQLite a una especificacion de liquidacion."""
    text = plain_text(label)
    if text.startswith("ganador del partido - "):
        return {"kind": "result", "selection": text.split(" - ", 1)[1]}
    if text.startswith("1x2 - "):
        return {"kind": "result", "selection": text.split(" - ", 1)[1]}
    if text.startswith("moneyline - "):
        return {"kind": "result", "selection": text.split(" - ", 1)[1]}

    btts = re.match(r"^(ambos marcan|both teams score|btts) - (si|yes|no)$", text)
    if btts:
        return {
            "kind": "btts",
            "side": "YES" if btts.group(2) in ("si", "yes") else "NO",
        }

    handicap = re.match(
        r"^handicap ([+-]?\d+(?:\.\d+)?) - (local|visitante|home|away)$", text
    )
    if handicap:
        return {
            "kind": "spread",
            "line": float(handicap.group(1)),
            "side": "HOME" if handicap.group(2) in ("local", "home") else "AWAY",
        }

    total = re.match(
        r"^(.+?) ([+-]?\d+(?:\.\d+)?) - (over|under|mas de|menos de)$", text
    )
    if total:
        family = total.group(1)
        if "goles" in family:
            kind = "goals"
        elif "corners" in family:
            kind = "corners"
        elif "tarjetas" in family or "cards" in family:
            kind = "cards"
        else:
            return None
        side = "OVER" if total.group(3) in ("over", "mas de") else "UNDER"
        half = any(
            token in family
            for token in ("1a parte", "1st half", "primera parte", "h1")
        )
        return {
            "kind": kind,
            "line": float(total.group(2)),
            "side": side,
            "half": half,
        }
    return None


def statistics_total(
    response: List[Dict[str, Any]], stat_type: str, block: str = "statistics"
) -> Optional[float]:
    """Suma un tipo de estadistica de ambos equipos; None si no existe."""
    wanted = plain_text(stat_type)
    total = 0.0
    found = False
    for team in response or []:
        for item in team.get(block) or []:
            if plain_text(item.get("type")) != wanted:
                continue
            try:
                total += float(item.get("value"))
                found = True
            except (TypeError, ValueError):
                continue
    return total if found else None


def cards_total(
    response: List[Dict[str, Any]], block: str = "statistics"
) -> Optional[float]:
    yellow = statistics_total(response, "Yellow Cards", block)
    red = statistics_total(response, "Red Cards", block)
    if yellow is None and red is None:
        return None
    return (yellow or 0.0) + (red or 0.0)


def final_score(fixture: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    goals = fixture.get("goals") or {}
    home, away = goals.get("home"), goals.get("away")
    if home is None or away is None:
        fulltime = ((fixture.get("score") or {}).get("fulltime") or {})
        home, away = fulltime.get("home"), fulltime.get("away")
    try:
        return int(home), int(away)
    except (TypeError, ValueError):
        return None



# ---------------------------------------------------------------------------
# Auto-liquidador
# ---------------------------------------------------------------------------
class AutoSettler:
    """Liquida las senales pendientes que ya tienen resultado en API-Football."""

    def __init__(
        self,
        db: Optional[SignalDB] = None,
        client: Optional[ApiFootballClient] = None,
        now: Optional[datetime] = None,
        min_hours: Optional[float] = None,
    ) -> None:
        self.db = db or SignalDB()
        self.client = client or ApiFootballClient()
        self.now = now or timeutil.now_local()
        self.min_hours = (
            config.AUTO_SETTLE_MIN_HOURS if min_hours is None else float(min_hours)
        )
        self._fixtures_by_date: Dict[str, List[Dict[str, Any]]] = {}
        self._stats_cache: Dict[Tuple[str, bool], List[Dict[str, Any]]] = {}
        self.results: List[Dict[str, Any]] = []
        self.counts: Dict[str, int] = {
            "revisadas": 0,
            "liquidadas": 0,
            "pendientes": 0,
            "sin_partido": 0,
            "sin_stats": 0,
            "errores": 0,
        }

    # -- presupuesto / cache ------------------------------------------------
    def _fixtures_for_date(self, date_str: str) -> List[Dict[str, Any]]:
        if date_str not in self._fixtures_by_date:
            self._fixtures_by_date[date_str] = self.client.get_fixtures(
                date_str, status=None
            )
        return self._fixtures_by_date[date_str]

    def _find_fixture(
        self, row: Dict[str, Any], date_str: str
    ) -> Optional[Dict[str, Any]]:
        """Busca el partido en la fecha exacta y, si no esta, en ±1 dia.

        Los partidos nocturnos de America pueden caer en el dia siguiente en
        UTC. El orden exacto -> anterior -> siguiente evita peticiones extra
        cuando la fecha coincide.
        """
        partido = str(row.get("partido") or "")
        candidates = [
            date_str,
            offset_day_key(date_str, -1),
            offset_day_key(date_str, 1),
        ]
        seen: set[str] = set()
        for candidate in candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            fixture = find_fixture(partido, self._fixtures_for_date(candidate))
            if fixture is not None:
                if candidate != date_str:
                    logger.info(
                        "Auto-liquidacion: id=%s encontrado en %s "
                        "(fecha calculada %s).",
                        row.get("id"),
                        candidate,
                        date_str,
                    )
                return fixture
        return None

    def _statistics_for(
        self, fixture_id: Any, half: bool
    ) -> List[Dict[str, Any]]:
        key = (str(fixture_id), bool(half))
        if key not in self._stats_cache:
            self._stats_cache[key] = self.client.get_statistics(
                fixture_id, half=half
            )
        return self._stats_cache[key]

    # -- resultados ---------------------------------------------------------
    def _record(
        self,
        row: Dict[str, Any],
        estado: str,
        motivo: str,
        ganancia: Optional[float] = None,
    ) -> None:
        self.results.append(
            {
                "id": row.get("id"),
                "partido": row.get("partido"),
                "mercado": row.get("mercado"),
                "estado": estado,
                "ganancia": ganancia,
                "motivo": motivo,
            }
        )

    def _settle(
        self,
        row: Dict[str, Any],
        estado: str,
        ganancia: float,
        motivo: str,
    ) -> None:
        self.db.settle_signal(int(row["id"]), estado, ganancia)
        self.counts["liquidadas"] += 1
        self._record(row, estado, motivo, ganancia)
        logger.info(
            "Auto-liquidacion: id=%s %s | %s -> %s (%+.2f USD) [%s]",
            row["id"],
            row["partido"],
            row["mercado"],
            estado,
            ganancia,
            motivo,
        )

    def _pending(
        self, row: Dict[str, Any], motivo: str, count_field: str = "pendientes"
    ) -> None:
        self.counts[count_field] += 1
        self._record(row, "PENDIENTE", motivo)


    # -- mercado ------------------------------------------------------------
    def _settle_final_market(
        self, row: Dict[str, Any], fixture: Dict[str, Any], home: int, away: int
    ) -> bool:
        spec = parse_market(row.get("mercado"))
        if spec is None:
            self._pending(row, "mercado no soportado")
            logger.info(
                "Auto-liquidacion: id=%s mercado no soportado: %s",
                row["id"],
                row["mercado"],
            )
            return False

        odds = float(row["cuota_1xbet"])
        stake = float(row["stake_usd"])
        kind = spec["kind"]

        if kind == "result":
            fixture_home, fixture_away = fixture_team_names(fixture)
            settled = settle_result_with_teams(
                home,
                away,
                spec["selection"],
                fixture_home,
                fixture_away,
                odds,
                stake,
            )
        elif kind == "btts":
            settled = settle_btts(home, away, spec["side"], odds, stake)
        elif kind == "spread":
            settled = settle_handicap(
                home, away, spec["line"], spec["side"], odds, stake
            )
        elif kind == "goals":
            settled = settle_total(
                home + away, spec["line"], spec["side"], odds, stake
            )
        elif kind in ("corners", "cards"):
            block = "statistics_1h" if spec.get("half") else "statistics"
            try:
                stats = self._statistics_for(
                    (fixture.get("fixture") or {}).get("id"),
                    bool(spec.get("half")),
                )
            except (ApiFootballBudgetExceeded, ApiFootballRateLimited) as exc:
                self.counts["errores"] += 1
                self._pending(row, f"API-Football detenida: {exc}")
                logger.warning("Auto-liquidacion detenida al pedir stats: %s", exc)
                return False
            except ApiFootballError as exc:
                self.counts["errores"] += 1
                self._pending(row, f"API-Football stats: {exc}")
                logger.warning("Auto-liquidacion: error de stats: %s", exc)
                return False
            if not stats:
                total = None
            elif kind == "corners":
                total = statistics_total(stats, "Corner Kicks", block)
            else:
                total = cards_total(stats, block)
            if total is None:
                self._pending(
                    row,
                    f"estadistica no disponible ({block})",
                    count_field="sin_stats",
                )
                self.counts["pendientes"] += 1
                logger.info(
                    "Auto-liquidacion: id=%s sin %s para %s; queda PENDIENTE.",
                    row["id"],
                    "corners" if kind == "corners" else "tarjetas",
                    row["partido"],
                )
                return False
            settled = settle_total(total, spec["line"], spec["side"], odds, stake)
        else:  # pragma: no cover
            settled = None

        if settled is None:
            self._pending(row, "no se pudo resolver el mercado")
            return False
        estado, ganancia = settled
        self._settle(row, estado, ganancia, "resultado final")
        return True


    # -- ejecucion ----------------------------------------------------------
    def run(self) -> Dict[str, Any]:
        pending_rows = self.db.list_signals("PENDIENTE")
        rows = [
            row for row in pending_rows if is_due(row, self.now, self.min_hours)
        ]
        logger.info(
            "Auto-liquidacion: %d pendientes vencidas de %d PENDIENTE.",
            len(rows),
            len(pending_rows),
        )

        for row in rows:
            self.counts["revisadas"] += 1
            date_str = signal_api_date(row)
            if date_str is None:
                self._pending(row, "sin fecha de inicio valida")
                continue
            try:
                fixture = self._find_fixture(row, date_str)
            except (ApiFootballBudgetExceeded, ApiFootballRateLimited) as exc:
                self.counts["errores"] += 1
                self._pending(row, f"API-Football detenida: {exc}")
                logger.warning("Auto-liquidacion detenida: %s", exc)
                break
            except ApiFootballAuthError as exc:
                self.counts["errores"] += 1
                self._pending(row, f"API-Football auth: {exc}")
                logger.error("Auto-liquidacion: autenticacion fallida: %s", exc)
                break
            except ApiFootballError as exc:
                self.counts["errores"] += 1
                self._pending(row, f"API-Football error: {exc}")
                logger.warning("Auto-liquidacion: error de API: %s", exc)
                continue

            if fixture is None:
                self._pending(row, "partido no encontrado", count_field="sin_partido")
                self.counts["pendientes"] += 1
                logger.info(
                    "Auto-liquidacion: id=%s sin partido para %s (probadas %s ±1 dia).",
                    row["id"],
                    row["partido"],
                    date_str,
                )
                continue

            status = str(
                ((fixture.get("fixture") or {}).get("status") or {}).get("short") or ""
            ).upper()
            if status in VOID_STATUSES:
                self._settle(row, "NULA", 0.0, f"partido {status}")
                continue
            if status not in FINAL_STATUSES:
                self._pending(row, f"estado {status or 'desconocido'}")
                logger.info(
                    "Auto-liquidacion: id=%s sigue %s; queda PENDIENTE.",
                    row["id"],
                    status or "sin estado",
                )
                continue

            score = final_score(fixture)
            if score is None:
                self._pending(row, "sin marcador final")
                continue
            self._settle_final_market(row, fixture, score[0], score[1])

        summary = dict(self.counts)
        summary["resultados"] = list(self.results)
        logger.info(
            "Auto-liquidacion: %d liquidadas, %d pendientes, %d sin partido, "
            "%d sin estadistica, %d errores.",
            summary["liquidadas"],
            summary["pendientes"],
            summary["sin_partido"],
            summary["sin_stats"],
            summary["errores"],
        )
        return summary



# ---------------------------------------------------------------------------
# Autotest:  python3 auto_settler.py
# ---------------------------------------------------------------------------
class _FakeClient:
    def __init__(
        self,
        fixtures: List[Dict[str, Any]],
        stats: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> None:
        self.fixtures = fixtures
        self.stats = stats or {}
        self.fixture_calls: List[str] = []
        self.stats_calls: List[Tuple[str, bool]] = []

    def get_fixtures(
        self, date_str: str, status: Optional[str] = "NS"
    ) -> List[Dict[str, Any]]:
        self.fixture_calls.append(date_str)
        return [
            f
            for f in self.fixtures
            if str((f.get("fixture") or {}).get("date") or "").startswith(date_str)
        ]

    def get_statistics(
        self, fixture_id: Any, half: bool = False
    ) -> List[Dict[str, Any]]:
        self.stats_calls.append((str(fixture_id), bool(half)))
        return self.stats.get(str(fixture_id), [])


def _fixture(
    fixture_id: int,
    home: str,
    away: str,
    home_goals: Optional[int],
    away_goals: Optional[int],
    status: str = "FT",
    date: str = "2026-11-18T14:00:00+00:00",
) -> Dict[str, Any]:
    return {
        "fixture": {
            "id": fixture_id,
            "date": date,
            "status": {"short": status},
        },
        "teams": {"home": {"name": home}, "away": {"name": away}},
        "goals": {"home": home_goals, "away": away_goals},
        "score": {
            "halftime": {"home": None, "away": None},
            "fulltime": {"home": home_goals, "away": away_goals},
        },
    }


def _stat_team(
    team: str, corners: int, cards: int, corners_1h: int = 0
) -> Dict[str, Any]:
    return {
        "team": {"name": team},
        "statistics": [
            {"type": "Corner Kicks", "value": corners},
            {"type": "Yellow Cards", "value": cards},
            {"type": "Red Cards", "value": 0},
        ],
        "statistics_1h": [{"type": "Corner Kicks", "value": corners_1h}],
    }



def _selftest() -> None:
    # 1) Normalizacion y matching estricto por ambos equipos.
    assert normalize_team_name("Inter Milano W") == "inter milano"
    assert normalize_team_name("Real Madrid W") == "real madrid"
    assert normalize_team_name("Coritiba FC PR") == "coritiba"
    assert normalize_team_name("Santos FC SP") == "santos"
    assert normalize_team_name("CR Vasco da Gama RJ") == "vasco da gama"
    assert normalize_team_name("SC Internacional RS") == "internacional"
    assert normalize_team_name("FK Austria Wien") == normalize_team_name(
        "Austria Wien"
    )
    assert normalize_team_name("Bayern Munich") == normalize_team_name(
        "Bayern München"
    )
    milano = _fixture(1, "Inter Milano W", "Real Madrid W", 1, 0)
    wanica = _fixture(2, "Inter Wanica", "Real Madrid", 1, 0)
    assert teams_match("Inter Milano vs Real Madrid", milano)
    assert not teams_match("Inter Milano vs Real Madrid", wanica)

    # 2) Vencimiento: 1 hora no, 3 horas si.
    now = datetime(2026, 11, 19, 12, 0, tzinfo=config.TIMEZONE)
    fresh = {"inicio": "2026-11-19 11:00 VET"}
    old = {"inicio": "2026-11-18 10:00 VET"}
    assert not is_due(fresh, now, 2.0)
    assert is_due(old, now, 2.0)

    # 3) Matematicas de liquidacion.
    assert split_line(2.25) == [2.0, 2.5]
    assert split_line(2.75) == [2.5, 3.0]
    assert settle_total(3, 3, "OVER", 2.0, 10) == ("NULA", 0.0)
    assert settle_total(3, 2.75, "OVER", 2.0, 10) == ("GANADA", 5.0)
    assert settle_total(2, 2.25, "OVER", 2.0, 10) == ("PERDIDA", -5.0)
    assert settle_handicap(1, 2, 1.5, "HOME", 2.0, 10) == ("GANADA", 10.0)
    assert settle_handicap(1, 2, -1.5, "HOME", 2.0, 10) == ("PERDIDA", -10.0)
    assert settle_result_with_teams(
        2, 0, "Alpha", "Alpha", "Beta", 2.0, 10
    ) == ("GANADA", 10.0)
    assert settle_btts(1, 1, "YES", 1.8, 10) == ("GANADA", 8.0)

    # 4) AutoSettler sobre una base temporal y un cliente falso.
    import os
    import tempfile

    handle, tmp_path = tempfile.mkstemp(suffix=".db")
    os.close(handle)
    os.unlink(tmp_path)
    try:
        fixtures = [
            _fixture(100, "Alpha", "Beta", 2, 0),
            _fixture(101, "Gamma", "Delta", 1, 2),
            _fixture(102, "Epsilon", "Zeta", 2, 1),
            _fixture(103, "Eta", "Theta", 1, 1),
            _fixture(104, "Iota", "Kappa", 1, 2),
            _fixture(105, "Corners", "Team", 0, 0),
            _fixture(106, "Cards", "Team", 0, 0),
            _fixture(107, "Real Madrid W", "Inter Milano W", 3, 1),
            _fixture(108, "Inter Wanica", "Real Madrid", 3, 0),
            _fixture(109, "NoStats", "Team", 0, 0),
            _fixture(110, "Postponed", "Team", None, None, status="PST"),
            _fixture(
                111,
                "Late Night",
                "Team",
                2,
                0,
                date="2026-11-18T23:30:00+00:00",
            ),
            _fixture(
                112,
                "Next Day",
                "Team",
                1,
                0,
                date="2026-11-19T12:00:00+00:00",
            ),
        ]
        stats = {
            "105": [_stat_team("Corners", 12, 0)],
            "106": [_stat_team("Cards", 0, 4, 0), _stat_team("Team", 0, 2, 0)],
            "107": [
                _stat_team("Real Madrid W", 12, 0, 6),
                _stat_team("Inter Milano W", 5, 0, 0),
            ],
        }
        client = _FakeClient(fixtures, stats)
        db = SignalDB(tmp_path)

        def add(
            partido: str,
            mercado: str,
            odds: float,
            stake: float,
            inicio: str = "2026-11-18 10:00 VET",
        ) -> int:
            signal_id = db.add_signal(
                {
                    "deporte": "Fútbol",
                    "liga": "Test",
                    "partido": partido,
                    "mercado": mercado,
                    "cuota_pinnacle": 1.9,
                    "cuota_1xbet": odds,
                    "ev_porcentaje": 5.0,
                    "stake_usd": stake,
                    "inicio": inicio,
                    "grupo_correlacion": "resultado",
                }
            )
            assert signal_id is not None
            return int(signal_id)

        result_id = add("Alpha vs Beta", "Ganador del partido - Alpha", 2.0, 10)
        push_id = add("Gamma vs Delta", "Goles Total 3 - Over", 1.9, 10)
        quarter_id = add("Epsilon vs Zeta", "Goles Total 2.75 - Over", 2.0, 10)
        btts_id = add("Eta vs Theta", "Ambos Marcan - Sí", 1.8, 10)
        handicap_id = add("Iota vs Kappa", "Handicap 1.5 - Local", 2.0, 10)
        corners_id = add("Corners vs Team", "Córners Total 9.5 - Over", 2.0, 10)
        cards_id = add("Cards vs Team", "Tarjetas Total 4.5 - Over", 2.0, 10)
        first_half_id = add(
            "Real Madrid vs Inter Milano", "Córners 1ª Parte 4 - Under", 2.396, 3
        )
        no_match_id = add(
            "Inter Milano vs Real Madrid", "Ganador del partido - Inter Milano", 2.0, 10
        )
        no_stats_id = add("NoStats vs Team", "Córners Total 9.5 - Over", 2.0, 10)
        void_id = add("Postponed vs Team", "Ganador del partido - Postponed", 2.0, 10)
        late_id = add(
            "Late Night vs Team",
            "Ganador del partido - Late Night",
            2.0,
            10,
            inicio="2026-11-18 21:30 VET",
        )
        next_id = add(
            "Next Day vs Team",
            "Ganador del partido - Next Day",
            2.0,
            10,
        )


        settler = AutoSettler(db=db, client=client, now=now, min_hours=2)
        summary = settler.run()

        assert summary["liquidadas"] == 11, summary
        assert summary["sin_partido"] == 1, summary
        assert summary["sin_stats"] == 1, summary
        assert {"2026-11-18", "2026-11-19", "2026-11-17"}.issubset(
            set(client.fixture_calls)
        ), client.fixture_calls
        assert ("107", True) in client.stats_calls, client.stats_calls

        expected = {
            result_id: ("GANADA", 10.0),
            push_id: ("NULA", 0.0),
            quarter_id: ("GANADA", 5.0),
            btts_id: ("GANADA", 8.0),
            handicap_id: ("GANADA", 10.0),
            corners_id: ("GANADA", 10.0),
            cards_id: ("GANADA", 10.0),
            first_half_id: ("PERDIDA", -3.0),
            void_id: ("NULA", 0.0),
            late_id: ("GANADA", 10.0),
            next_id: ("GANADA", 10.0),
        }
        for signal_id, (estado, ganancia) in expected.items():
            row = db.get(signal_id)
            assert row["estado"] == estado, (signal_id, row)
            assert abs(float(row["ganancia_neta"]) - ganancia) < 0.01, (signal_id, row)
        assert db.get(no_match_id)["estado"] == "PENDIENTE"
        assert db.get(no_stats_id)["estado"] == "PENDIENTE"
        db.close()
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(tmp_path + suffix)
            except OSError:
                pass

    print("auto_settler: todos los tests OK")
    print("  Matching estricto: Inter Milano no coincide con Inter Wanica")
    print("  Mercados: 1X2, goles, ambos marcan, handicap, corners y tarjetas")


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    _selftest()

