"""
main.py
=======
Orquestador del bot de valor (+EV) 1xBet vs Pinnacle.

Flujo de una ejecucion:
    0. Auto-liquida las apuestas PENDIENTES vencidas con API-Football (solo en
       escaneos reales; se omite en --demo y --dry-run).
    1. Descarga cuotas de Pinnacle + 1xBet (OddsPapi v4) para cada deporte
       activo (SPORTS_ACTIVE: por defecto solo Futbol, sportId 10).
    2. Analiza el Ganador del Partido (1X2 / Moneyline) y, de la MISMA respuesta
       de /v4/odds (sin peticiones extra), los mercados secundarios de 2 vias:
       totales de goles/puntos, handicaps/spreads, corners (totales y 1a parte)
       y tarjetas totales. Cada mercado se identifica por tipo + linea exacta.
    3. Elimina el margen de Pinnacle (devigging multiplicativo).
    4. Calcula el EV con la cuota de 1xBet y el stake por Kelly fraccionado.
    5. Filtra por EV minimo (3%) y aplica la regla estricta de UNA SOLA
       apuesta total por encuentro (se queda con la de mayor +EV). Ademas
       descarta lo ya alertado para el mismo partido normalizado, cruzando
       alias entre OddsPapi y API-Football.
    6. Redacta la alerta (OpenRouter, con fallback) y la envia por ntfy.
    7. Guarda la senal en SQLite como PENDIENTE.

Fuente paralela (API-Football, solo futbol):
    Despues de OddsPapi se consulta api_football_client.py, que usa su PROPIO
    presupuesto (data/apifootball_usage.json, APIFOOTBALL_DAILY_LIMIT=90/dia y
    APIFOOTBALL_CALLS_PER_RUN=28 cuotas por corrida). Sus cuotas de Pinnacle y
    1xBet pasan por el MISMO motor +EV, el mismo tope (MAX_ODDS) y la misma base
    de datos, asi que las senales son indistinguibles. Se desactiva con
    --no-apifootball o APIFOOTBALL_ENABLED=false.

Uso:
    python3 main.py                  # escaneo real
    python3 main.py --demo           # datos de ejemplo, sin gastar API
    python3 main.py --demo --dry-run # ver que haria, sin enviar ni guardar
    python3 main.py --test-notify    # probar la push en el iPhone
    python3 main.py --usage          # presupuesto de peticiones
    python3 main.py --stats          # metricas de la base de datos
    python3 main.py --settle-only    # solo auto-liquida pendientes (API-Football)

Reparto de peticiones (plan gratuito: 8/dia y 250/mes):
    Cada corrida gasta 1 peticion de /v4/fixtures + MAX_ODDS_CALLS_PER_RUN (2)
    de /v4/odds = 3 peticiones. Asi las 3 rondas del dia (9:30, 13:30 y 18:00
    VET) no se comen el presupuesto en la primera: el bot se detiene solo al
    tocar el tope y lo que falte se consulta en la ronda siguiente.
    Antes de cada consulta de cuotas se espera ODDS_PAUSE_SECONDS (3s): pedir
    /v4/odds justo despues de /v4/fixtures provoca 429, y cada reintento de ese
    429 gastaria una peticion mas del plan.

Programar 3 escaneos al dia (macOS, launchd; hora local de la Mac = VET):
    El agente ~/Library/LaunchAgents/com.bot1xbet.runner.plist dispara el bot a
    las 9:30, 13:30 y 18:00. Se instala y activa con:
        cp com.bot1xbet.runner.plist ~/Library/LaunchAgents/
        launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.bot1xbet.runner.plist
    La salida va a logs/launchd.log y logs/launchd.err.log. El crontab antiguo
    ya no se usa (se elimino para no ejecutar el bot dos veces).
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, List, Optional, Sequence, Tuple

import config
import math_engine
import timeutil
from ai_filter import AIAlertWriter
from api_football_client import (
    ApiFootballAuthError,
    ApiFootballBudgetExceeded,
    ApiFootballClient,
    ApiFootballError,
)
from auto_settler import AutoSettler
from database import SignalDB
from notifier import NtfyNotifier
from team_names import same_match
from oddspapi_client import (
    AuthError,
    BudgetExceeded,
    EventOdds,
    OddsPapiClient,
    OddsPapiError,
    is_midnight_utc,
    parse_fixture_odds,
    parse_fixtures,
    starts_after_cutoff,
)

logger = logging.getLogger("bot")


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    if root.handlers:  # ya configurado
        root.setLevel(level)
        return

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt=f"%Y-%m-%d %H:%M:%S {timeutil.LABEL}",
    )
    # Los logs van en hora de Argentina (UTC-3), no en la del sistema.
    formatter.converter = timeutil.log_time

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    console.setLevel(level)

    file_handler = RotatingFileHandler(
        config.LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(logging.DEBUG)

    root.addHandler(console)
    root.addHandler(file_handler)
    root.setLevel(level)

    # El detalle HTTP de urllib3 solo interesa en modo verbose.
    logging.getLogger("urllib3").setLevel(logging.DEBUG if verbose else logging.WARNING)


# ---------------------------------------------------------------------------
# Datos de demostracion (misma estructura que /v4/fixtures + /v4/odds)
# ---------------------------------------------------------------------------
def _demo_outcome(outcome_id: Any, price: float, name: str | None = None) -> Dict[str, Any]:
    """Outcome v4: id 1/X/2 (u O/U), activo y cuota dentro de players["0"]."""
    outcome: Dict[str, Any] = {
        "bookmakerOutcomeId": outcome_id,
        "active": True,
        "players": {"0": {"price": price, "active": True}},
    }
    if name:
        outcome["name"] = name
    return outcome


def _demo_market(
    market_id: Any,
    name: str,
    outcomes: List[Dict[str, Any]],
    line: float | None = None,
) -> Dict[str, Any]:
    market: Dict[str, Any] = {"marketId": market_id, "marketName": name, "outcomes": outcomes}
    if line is not None:
        market["line"] = line
    return market


DEMO_FIXTURES: Dict[str, Dict[str, Any]] = {
    "futbol": {
        "data": [
            {
                "fixtureId": "demo_f1",
                "sportId": 10,
                "participant1Name": "Arsenal",
                "participant2Name": "Chelsea",
                "hasOdds": True,
                "statusName": "Pre-Game",
                "startTime": "2025-06-01T20:00:00Z",
                "leagueName": "Premier League",
            },
            {
                "fixtureId": "demo_f2",
                "sportId": 10,
                "participant1Name": "Bayern Munich",
                "participant2Name": "Borussia Dortmund",
                "hasOdds": True,
                "statusName": "Pre-Game",
                "startTime": "2025-06-02T19:30:00Z",
                "leagueName": "Bundesliga",
            },
        ]
    },
    "baloncesto": {
        "data": [
            {
                "fixtureId": "demo_b1",
                "sportId": 11,
                "participant1Name": "Los Angeles Lakers",
                "participant2Name": "Boston Celtics",
                "hasOdds": True,
                "statusName": "Pre-Game",
                "startTime": "2025-06-01T22:00:00Z",
                "leagueName": "NBA",
            }
        ]
    },
}

# Cuotas de ejemplo: h2h + totales + corners + tarjetas + handicap (futbol) y
# h2h + puntos + spread (baloncesto). Todas las lineas secundarias coinciden
# entre Pinnacle y 1xBet, que es lo que exige el emparejamiento estricto.
DEMO_ODDS: Dict[str, List[Dict[str, Any]]] = {
    "futbol": [
        {
            "data": {
                "fixtureId": "demo_f1",
                "bookmakerOdds": {
                    "pinnacle": {
                        "markets": [
                            _demo_market(101, "1X2", [
                                _demo_outcome("1", 2.00),
                                _demo_outcome("X", 3.50),
                                _demo_outcome("2", 4.20),
                            ]),
                            _demo_market(501, "Total Goals", [
                                _demo_outcome("O", 1.95, "Over"),
                                _demo_outcome("U", 1.90, "Under"),
                            ], line=2.5),
                            _demo_market(510, "Total Corners", [
                                _demo_outcome("O", 1.90, "Over"),
                                _demo_outcome("U", 1.90, "Under"),
                            ], line=9.5),
                            _demo_market(520, "Total Cards", [
                                _demo_outcome("O", 2.10, "Over"),
                                _demo_outcome("U", 1.70, "Under"),
                            ], line=4.5),
                            _demo_market(530, "Asian Handicap", [
                                _demo_outcome("1", 2.30, "Arsenal"),
                                _demo_outcome("2", 1.60, "Chelsea"),
                            ], line=-1.5),
                        ]
                    },
                    "1xbet": {
                        "markets": [
                            _demo_market(101, "1X2", [
                                _demo_outcome("1", 2.25),
                                _demo_outcome("X", 3.40),
                                _demo_outcome("2", 4.00),
                            ]),
                            _demo_market(501, "Total Goals", [
                                _demo_outcome("O", 2.10, "Over"),
                                _demo_outcome("U", 1.80, "Under"),
                            ], line=2.5),
                            _demo_market(510, "Total Corners", [
                                _demo_outcome("O", 2.08, "Over"),
                                _demo_outcome("U", 1.78, "Under"),
                            ], line=9.5),
                            _demo_market(520, "Total Cards", [
                                _demo_outcome("O", 1.85, "Over"),
                                _demo_outcome("U", 1.95, "Under"),
                            ], line=4.5),
                            _demo_market(530, "Handicap", [
                                _demo_outcome("1", 2.60, "Arsenal"),
                                _demo_outcome("2", 1.52, "Chelsea"),
                            ], line=-1.5),
                        ]
                    },
                },
            }
        },
        {
            "data": {
                "fixtureId": "demo_f2",
                "bookmakerOdds": {
                    "pinnacle": {
                        "markets": [
                            _demo_market(101, "1X2", [
                                _demo_outcome("1", 1.95),
                                _demo_outcome("X", 3.60),
                                _demo_outcome("2", 3.90),
                            ]),
                        ]
                    },
                    "1xbet": {
                        "markets": [
                            _demo_market(101, "1X2", [
                                _demo_outcome("1", 2.15),
                                _demo_outcome("X", 3.50),
                                _demo_outcome("2", 3.60),
                            ]),
                        ]
                    },
                },
            }
        },
    ],
    "baloncesto": [
        {
            "data": {
                "fixtureId": "demo_b1",
                "bookmakerOdds": {
                    "pinnacle": {
                        "markets": [
                            _demo_market(102, "Moneyline", [
                                _demo_outcome("1", 1.85, "Los Angeles Lakers"),
                                _demo_outcome("2", 2.05, "Boston Celtics"),
                            ]),
                            _demo_market(900, "Total Points", [
                                _demo_outcome("O", 1.91, "Over"),
                                _demo_outcome("U", 1.91, "Under"),
                            ], line=214.5),
                            _demo_market(901, "Spread", [
                                _demo_outcome("1", 1.90, "Los Angeles Lakers"),
                                _demo_outcome("2", 1.90, "Boston Celtics"),
                            ], line=-4.5),
                        ]
                    },
                    "1xbet": {
                        "markets": [
                            _demo_market(102, "Moneyline", [
                                _demo_outcome("1", 2.00, "Los Angeles Lakers"),
                                _demo_outcome("2", 1.90, "Boston Celtics"),
                            ]),
                            _demo_market(900, "Total Points", [
                                _demo_outcome("O", 2.08, "Over"),
                                _demo_outcome("U", 1.78, "Under"),
                            ], line=214.5),
                            _demo_market(901, "Spread", [
                                _demo_outcome("1", 2.10, "Los Angeles Lakers"),
                                _demo_outcome("2", 1.80, "Boston Celtics"),
                            ], line=-4.5),
                        ]
                    },
                },
            }
        },
    ],
}


def demo_events(sport_key: str) -> List[EventOdds]:
    """Eventos sinteticos con la misma forma que /v4/fixtures + /v4/odds."""
    fixtures_payload = DEMO_FIXTURES.get(sport_key)
    odds_payloads = DEMO_ODDS.get(sport_key, [])
    if not fixtures_payload:
        return []

    fixtures = {fixture.fixture_id: fixture for fixture in parse_fixtures(fixtures_payload)}
    sport_cfg = config.SPORTS.get(sport_key, {})

    events: List[EventOdds] = []
    for payload in odds_payloads:
        data = payload.get("data") or {}
        fixture = fixtures.get(str(data.get("fixtureId")))
        if fixture is None:
            continue
        event = parse_fixture_odds(
            payload,
            fixture,
            config.sport_label(sport_key),
            bool(sport_cfg.get("three_way", True)),
        )
        if event is not None:
            events.append(event)
    return events


# ---------------------------------------------------------------------------
# Construccion de la senal
# ---------------------------------------------------------------------------
def team_name_for_outcome(event: EventOdds, outcome: str) -> str:
    if outcome == "HOME":
        return event.home
    if outcome == "AWAY":
        return event.away
    return config.OUTCOME_LABELS.get("DRAW", "Empate")


def market_label(market_key: str, event: EventOdds, outcome: str) -> str:
    """Etiqueta unica del mercado, con linea y resultado.

    Es la clave de deduplicacion en SQLite (partido, mercado):
        "Ganador del partido - Arsenal"
        "Goles Total 2.5 - Over"
        "Córners Total 9.5 - Under"
        "Tarjetas Total 4.5 - Over"
        "Handicap -1.5 - Local"
    """
    base = config.market_label(market_key)
    if market_key == "h2h":
        return f"{base} - {team_name_for_outcome(event, outcome)}"
    return f"{base} - {config.OUTCOME_LABELS.get(outcome, outcome)}"


# ---------------------------------------------------------------------------
# Grupos de correlacion
# ---------------------------------------------------------------------------
# Dos apuestas del mismo grupo dependen del mismo marcador (si acierta una, la
# otra casi seguro tambien), asi que duplican riesgo en vez de diversificarlo.
# Se permite como maximo UNA apuesta por grupo y partido, y ademas el mejor +EV
# dentro del grupo (no el primero que aparezca).
CORRELATION_GROUPS: Dict[str, Tuple[str, ...]] = {
    # Dependen del marcador / ganador: 1X2, handicap y totales de goles/puntos.
    "resultado": ("h2h", "spread", "total_goals", "total_points"),
    "corners": ("total_corners", "total_corners_h1"),
    "tarjetas": ("total_cards",),
}

_GROUP_BY_FAMILY: Dict[str, str] = {
    family: group
    for group, families in CORRELATION_GROUPS.items()
    for family in families
}


def correlation_group(market_key: str) -> str:
    """Grupo de correlacion de una clave de mercado.

    "h2h" -> "resultado", "total_corners:9.5" -> "corners",
    "total_cards:4.5" -> "tarjetas". Una familia desconocida cae en
    "resultado", la opcion conservadora (como mucho una apuesta por marcador).
    """
    family = str(market_key).split(":", 1)[0]
    return _GROUP_BY_FAMILY.get(family, "resultado")


def best_per_group(signals: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Compatibilidad: una senal por grupo de correlacion (ya no se usa en main)."""
    best: Dict[str, Dict[str, Any]] = {}
    for signal in signals:
        group = str(signal.get("grupo_correlacion") or "resultado")
        current = best.get(group)
        if current is None or float(signal["ev_porcentaje"]) > float(current["ev_porcentaje"]):
            best[group] = signal
    order = {group: index for index, group in enumerate(CORRELATION_GROUPS)}
    return sorted(
        best.values(),
        key=lambda s: order.get(str(s.get("grupo_correlacion")), len(order)),
    )


def build_signal(
    sport_key: str,
    event: EventOdds,
    opportunity: math_engine.Opportunity,
) -> Dict[str, Any]:
    return {
        "fecha": None,
        "deporte": config.sport_label(sport_key),
        "liga": event.league,
        "partido": event.label,
        "mercado": market_label(opportunity.market_key, event, opportunity.outcome),
        "grupo_correlacion": correlation_group(opportunity.market_key),
        "cuota_pinnacle": round(opportunity.pinnacle_price, 3),
        "cuota_1xbet": round(opportunity.xbet_price, 3),
        "ev_porcentaje": round(opportunity.ev_percent, 2),
        "stake_usd": float(opportunity.stake),
        "probabilidad": round(opportunity.fair_probability, 4),
        "cuota_justa": round(opportunity.fair_odds, 3),
        "kelly": round(opportunity.kelly_full, 4),
        "inicio": event.start_time,
        "alerta_ia": "",
        "notificado": False,
    }


# ---------------------------------------------------------------------------
# Escaneo
# ---------------------------------------------------------------------------
def _empty_counters() -> Dict[str, int]:
    return {
        "eventos": 0, "mercados": 0, "oportunidades": 0,
        "nuevas": 0, "duplicadas": 0, "correlacion": 0, "enviadas": 0,
        "descartados_tiempo": 0,
    }


PREGAME_MARGIN_MINUTES = 5


def event_start_utc_value(event: EventOdds) -> str:
    """Hora UTC original del evento (nunca la version local)."""
    return str(event.start_time_utc or event.start_time or "").strip()


def pregame_rejection_reason(
    event: EventOdds,
    now: Optional[datetime] = None,
    margin_minutes: int = PREGAME_MARGIN_MINUTES,
) -> str:
    """Devuelve el motivo para descartar, o "" si el evento es pre-partido.

    Se compara SIEMPRE en UTC contra ``ahora + margen``. Una hora
    ``00:00:00 UTC`` se trata como fecha sin hora real y se descarta si no
    puede confirmarse que el partido sigue sin empezar.
    """
    raw = event_start_utc_value(event)
    if not raw:
        return "sin hora de inicio UTC"
    if is_midnight_utc(raw):
        return "00:00 UTC sin hora real (no confirmado NS)"
    if not starts_after_cutoff(raw, now=now, margin_minutes=margin_minutes):
        return f"inicio <= ahora + {margin_minutes} min"
    return ""


def attach_balance_metrics(signal: Dict[str, Any], db: SignalDB) -> None:
    """Adjunta a la senal las metricas que usa el mensaje de ntfy."""
    try:
        metrics = db.get_metrics()
    except Exception as exc:  # una notificacion no debe romper el escaneo
        logger.debug("No se pudieron leer metricas para la alerta: %s", exc)
        return
    signal["banca_actual"] = metrics.get("banca_actual")
    signal["beneficio_neto"] = metrics.get("neto")
    signal["yield"] = metrics.get("yield")
    signal["stake_pendiente"] = metrics.get("stake_pendiente")
    signal["pendientes"] = metrics.get("pendientes")


def analyze_events(
    sport_key: str,
    events: List[EventOdds],
    *,
    db: SignalDB,
    ai_writer: AIAlertWriter,
    notifier: NtfyNotifier,
    bankroll: float,
    dry_run: bool,
    use_ai: bool,
    use_notify: bool,
    enforce_pregame: bool = True,
    now: Optional[datetime] = None,
    seen: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, int]:
    """Evalua una lista de eventos y guarda/notifica las senales +EV.

    Es independiente del proveedor: da igual que los eventos vengan de OddsPapi
    o de API-Football, ambos llegan ya normalizados como ``EventOdds``.
    ``enforce_pregame`` se desactiva solo con datos sinteticos de --demo.
    """
    counters = _empty_counters()
    counters["eventos"] = len(events)

    for event in events:
        if enforce_pregame:
            reason = pregame_rejection_reason(event, now=now)
            if reason:
                counters["descartados_tiempo"] += 1
                logger.warning(
                    "Descartado %s: %s (inicio UTC %s).",
                    event.label,
                    reason,
                    event_start_utc_value(event) or "?",
                )
                continue

        # 1) Reune TODAS las oportunidades +EV del evento con su grupo.
        candidates: List[Dict[str, Any]] = []
        for market_key in event.markets():
            if market_key != "h2h" and not config.SECONDARY_MARKETS_ENABLED:
                continue

            pinnacle_prices = event.prices(config.REFERENCE_BOOK, market_key)
            xbet_prices = event.prices(config.EXECUTION_BOOK, market_key)
            if len(pinnacle_prices) < 2 or not xbet_prices:
                continue
            # Los secundarios son de 2 vias: se exigen completos en ambas casas
            # (el parser ya garantiza la misma linea numerica exacta).
            if market_key != "h2h" and (len(pinnacle_prices) != 2 or len(xbet_prices) != 2):
                continue

            counters["mercados"] += 1
            opportunities = math_engine.evaluate_market(
                pinnacle_prices=pinnacle_prices,
                xbet_prices=xbet_prices,
                bankroll=bankroll,
                market_key=market_key,
            )
            if not opportunities:
                logger.debug(
                    "%s | %s: sin valor (Pinnacle %s / 1xBet %s)",
                    event.label,
                    market_key,
                    pinnacle_prices,
                    xbet_prices,
                )
                continue

            for opportunity in opportunities:
                counters["oportunidades"] += 1
                candidates.append(build_signal(sport_key, event, opportunity))

        if not candidates:
            continue

        # 2) Regla estricta: UNA SOLA apuesta total por encuentro. Si hay
        # varias oportunidades, se conserva la de mayor +EV (sin importar grupo).
        selected = [max(candidates, key=lambda item: float(item["ev_porcentaje"]))]
        if len(candidates) > 1:
            counters["correlacion"] += len(candidates) - 1
            logger.info(
                "%s: %d oportunidades +EV -> 1 apuesta (mejor EV, una por encuentro): %s",
                event.label,
                len(candidates),
                selected[0]["mercado"],
            )

        # 3) Deduplicacion: una sola apuesta por encuentro entre fuentes.
        for signal in selected:
            if seen is not None and any(
                same_match(
                    signal["partido"],
                    str(other.get("partido") or ""),
                    signal.get("inicio", ""),
                    other.get("inicio", ""),
                )
                for other in seen
            ):
                counters["duplicadas"] += 1
                logger.info(
                    "Encuentro ya apostado en esta corrida, se omite: %s | %s",
                    signal["partido"],
                    signal["mercado"],
                )
                continue

            if db.exists_match(signal["partido"], signal.get("inicio", "")):
                counters["duplicadas"] += 1
                logger.info(
                    "Ya existe una apuesta para este encuentro, se omite: %s | %s",
                    signal["partido"],
                    signal["mercado"],
                )
                continue

            if db.exists(signal["partido"], signal["mercado"], signal.get("inicio", "")):
                counters["duplicadas"] += 1
                logger.info(
                    "Duplicada, se omite: %s | %s (+EV %.2f%%)",
                    signal["partido"],
                    signal["mercado"],
                    signal["ev_porcentaje"],
                )
                continue

            logger.info(
                "VALOR: %s | %s | grupo %s | 1xBet %.2f vs Pinnacle %.2f | +EV %.2f%% | stake %.0f USD",
                signal["partido"],
                signal["mercado"],
                signal["grupo_correlacion"],
                signal["cuota_1xbet"],
                signal["cuota_pinnacle"],
                signal["ev_porcentaje"],
                signal["stake_usd"],
            )

            if use_ai:
                signal["alerta_ia"] = ai_writer.write_alert(signal)

            if dry_run:
                print_signal(signal, prefix="[DRY-RUN] ")
                counters["nuevas"] += 1
                if seen is not None:
                    seen.append(signal)
                continue

            signal_id = db.add_signal(signal)
            if signal_id is None:
                counters["duplicadas"] += 1
                continue
            counters["nuevas"] += 1
            if seen is not None:
                seen.append(signal)

            if use_notify:
                attach_balance_metrics(signal, db)
                if notifier.send_signal(signal, signal["alerta_ia"]):
                    db.mark_notificado(signal_id)
                    counters["enviadas"] += 1
            print_signal(signal, prefix="[GUARDADA] ")

    return counters


def scan_sport(
    sport_key: str,
    *,
    db: SignalDB,
    client: Optional[OddsPapiClient],
    ai_writer: AIAlertWriter,
    notifier: NtfyNotifier,
    bankroll: float,
    demo: bool,
    dry_run: bool,
    use_ai: bool,
    use_notify: bool,
    seen: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, int]:
    """Analiza un deporte con OddsPapi (o datos de demo) y devuelve contadores."""
    if demo:
        events = demo_events(sport_key)
        logger.info("[DEMO] %s: %d eventos sinteticos", config.sport_label(sport_key), len(events))
    else:
        if client is None:
            return _empty_counters()
        try:
            # h2h + mercados secundarios: todos llegan en la misma respuesta.
            events = client.get_usable_events(sport_key)
        except BudgetExceeded as exc:
            logger.warning("Presupuesto de API agotado: %s", exc)
            raise
        except AuthError:
            raise
        except OddsPapiError as exc:
            logger.error("Error consultando %s: %s", config.sport_label(sport_key), exc)
            return _empty_counters()

    return analyze_events(
        sport_key,
        events,
        db=db,
        ai_writer=ai_writer,
        notifier=notifier,
        bankroll=bankroll,
        dry_run=dry_run,
        use_ai=use_ai,
        use_notify=use_notify,
        enforce_pregame=not demo,
        seen=seen,
    )


def scan_api_football(
    *,
    db: SignalDB,
    client: ApiFootballClient,
    ai_writer: AIAlertWriter,
    notifier: NtfyNotifier,
    bankroll: float,
    dry_run: bool,
    use_ai: bool,
    use_notify: bool,
    seen: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, int]:
    """Fuente PARALELA (solo futbol): API-Football.

    Se ejecuta DESPUES de OddsPapi y no comparte presupuesto con el: sus
    peticiones se cuentan en data/apifootball_usage.json. Las senales pasan por
    el mismo motor +EV, el mismo tope de cuota y la misma base de datos.
    """
    try:
        events = client.get_usable_events()
    except ApiFootballBudgetExceeded as exc:
        logger.warning("API-Football: %s", exc)
        return _empty_counters()
    except ApiFootballAuthError as exc:
        logger.error("API-Football: autenticacion fallida: %s", exc)
        return _empty_counters()
    except ApiFootballError as exc:
        logger.error("API-Football: %s", exc)
        return _empty_counters()

    if not events:
        logger.info("API-Football: sin eventos con cuotas de Pinnacle y 1xBet.")
        return _empty_counters()

    return analyze_events(
        "futbol",
        events,
        db=db,
        ai_writer=ai_writer,
        notifier=notifier,
        bankroll=bankroll,
        dry_run=dry_run,
        use_ai=use_ai,
        use_notify=use_notify,
        enforce_pregame=True,
        seen=seen,
    )


def print_signal(signal: Dict[str, Any], prefix: str = "") -> None:
    print(
        f"{prefix}+{signal['ev_porcentaje']:.2f}% | {signal['partido']} | {signal['mercado']} | "
        f"grupo {signal.get('grupo_correlacion') or '?'} | "
        f"1xBet {signal['cuota_1xbet']:.2f} (Pinnacle {signal['cuota_pinnacle']:.2f}) | "
        f"stake {signal['stake_usd']:.0f} USD"
    )
    if signal.get("alerta_ia"):
        print(f"           IA: {signal['alerta_ia']}")


def run_scan(args: argparse.Namespace) -> int:
    sports = config.sports_to_scan(args.sport)
    bankroll = float(args.bankroll) if args.bankroll else config.BANKROLL_INICIAL

    for issue in config.validation_issues():
        logger.warning(issue)

    db = SignalDB()
    try:
        notifier = NtfyNotifier()
        if args.no_notify or args.dry_run:
            logger.info("Notificaciones push desactivadas en esta ejecucion.")
        elif not notifier.configured:
            logger.warning("ntfy sin configurar correctamente: las alertas no se enviaran.")

        # Paper trading: antes de buscar senales nuevas, liquida las pendientes
        # cuyo partido ya termino. No se hace en demo ni dry-run.
        if not args.demo and not args.dry_run:
            if not config.APIFOOTBALL_ENABLED or args.no_apifootball:
                logger.info("Auto-liquidacion: API-Football desactivada, se omite.")
            elif not config.APIFOOTBALL_API_KEY:
                logger.info("Auto-liquidacion: sin APIFOOTBALL_API_KEY, se omite.")
            else:
                try:
                    settlement = AutoSettler(db=db).run()
                    logger.info(
                        "Auto-liquidacion: %d liquidadas, %d pendientes.",
                        settlement["liquidadas"],
                        settlement["pendientes"],
                    )
                    if settlement["liquidadas"] and not args.no_notify:
                        notifier.send_settlement_summary(
                            settlement, db.get_metrics()
                        )
                except Exception as exc:  # no debe tumbar el escaneo
                    logger.warning(
                        "Auto-liquidacion: error inesperado: %s", exc, exc_info=True
                    )

        stats = db.stats(config.BANKROLL_INICIAL)
        if not args.bankroll and stats["total_senales"] > 0:
            bankroll = stats["banca_actual"]
            logger.info("Banca actual (inicial + resultado): %.2f USD", bankroll)
        else:
            logger.info("Banca usada para el calculo de stakes: %.2f USD", bankroll)

        ai_writer = AIAlertWriter(enabled=not args.no_ai)
        if not ai_writer.available:
            logger.info("Redaccion con IA desactivada: se usara la plantilla de respaldo.")

        client: Optional[OddsPapiClient] = None
        if not args.demo:
            if not config.ODDSPAPI_API_KEY:
                logger.error(
                    "Falta ODDSPAPI_API_KEY. Usa --demo para probar sin API o configura el .env."
                )
                return 2
            client = OddsPapiClient()
            budget = client.usage()
            logger.info(
                "Presupuesto API: %d/%d hoy, %d/%d este mes",
                budget["peticiones_hoy"],
                budget["limite_diario"],
                budget["peticiones_mes"],
                budget["limite_mensual"],
            )
            logger.info(
                "Reparto de esta corrida: 1 peticion de fixtures + hasta %d de "
                "cuotas (MAX_ODDS_CALLS_PER_RUN).",
                client.max_odds_calls,
            )
            if budget["restantes_hoy"] <= client.max_odds_calls:
                logger.warning(
                    "Quedan %d peticiones hoy: la corrida no podra consultar "
                    "todas las cuotas (el bot se detiene solo).",
                    budget["restantes_hoy"],
                )

        seen_signals: List[Dict[str, Any]] = []
        total = {
            "eventos": 0, "mercados": 0, "oportunidades": 0,
            "nuevas": 0, "duplicadas": 0, "correlacion": 0, "enviadas": 0,
            "descartados_tiempo": 0,
        }
        for sport_key in sports:
            try:
                counters = scan_sport(
                    sport_key,
                    db=db,
                    client=client,
                    ai_writer=ai_writer,
                    notifier=notifier,
                    bankroll=bankroll,
                    demo=args.demo,
                    dry_run=args.dry_run,
                    use_ai=not args.no_ai,
                    use_notify=not (args.no_notify or args.dry_run),
                    seen=seen_signals,
                )
            except BudgetExceeded as exc:
                logger.warning("Se detiene el escaneo: %s", exc)
                break
            except AuthError as exc:
                logger.error("Autenticacion fallida: %s", exc)
                return 3
            for key in total:
                total[key] += counters.get(key, 0)

        # API-Football: fuente PARALELA, siempre despues de OddsPapi. No consume
        # el plan de OddsPapi (contador propio) y solo cubre futbol.
        af_client: Optional[ApiFootballClient] = None
        if not config.APIFOOTBALL_ENABLED or args.no_apifootball:
            logger.info("API-Football: desactivada en esta ejecucion.")
        elif args.demo:
            logger.info("API-Football: se omite en modo demo (no consume API real).")
        elif not config.APIFOOTBALL_API_KEY:
            logger.info("API-Football: sin APIFOOTBALL_API_KEY, se omite.")
        elif "futbol" not in sports:
            logger.info("API-Football: solo cubre futbol y no esta activo, se omite.")
        else:
            af_client = ApiFootballClient()
            af_budget = af_client.usage()
            logger.info(
                "API-Football: %d/%d peticiones hoy, hasta %d cuotas esta corrida "
                "(pausa %.1fs, maximo %d peticiones cada %.0fs)",
                af_budget["peticiones_hoy"],
                af_budget["limite_diario"],
                af_client.max_calls,
                af_client.pause,
                af_client.rate_limit_per_minute,
                af_client.rate_limit_window_seconds,
            )
            if af_budget["restantes_hoy"] <= af_client.max_calls:
                logger.warning(
                    "API-Football: quedan %d peticiones hoy, no alcanza para %d cuotas.",
                    af_budget["restantes_hoy"],
                    af_client.max_calls,
                )
            try:
                af_counters = scan_api_football(
                    db=db,
                    client=af_client,
                    ai_writer=ai_writer,
                    notifier=notifier,
                    bankroll=bankroll,
                    dry_run=args.dry_run,
                    use_ai=not args.no_ai,
                    use_notify=not (args.no_notify or args.dry_run),
                    seen=seen_signals,
                )
                for key in total:
                    total[key] += af_counters.get(key, 0)
            except Exception as exc:  # una fuente caida no debe tumbar la corrida
                logger.error("API-Football: error inesperado: %s", exc, exc_info=True)

        print_summary(total, bankroll, client, db, af_client)
        return 0
    finally:
        db.close()


def print_summary(
    totals: Dict[str, int],
    bankroll: float,
    client: Optional[OddsPapiClient],
    db: SignalDB,
    af_client: Optional[ApiFootballClient] = None,
) -> None:
    print()
    print("=" * 64)
    print("RESUMEN DEL ESCANEO")
    print("=" * 64)
    print(f"Eventos analizados   : {totals['eventos']}")
    print(f"Mercados evaluados   : {totals['mercados']}")
    print(f"Oportunidades +EV    : {totals['oportunidades']}")
    print(f"Senales nuevas       : {totals['nuevas']}")
    print(f"Alertas push enviadas: {totals['enviadas']}")
    print(f"Duplicadas omitidas  : {totals['duplicadas']}")
    print(f"Descartadas 1/partido: {totals.get('correlacion', 0)} (regla una apuesta por encuentro)")
    print(f"Descartadas por inicio: {totals.get('descartados_tiempo', 0)} (ya empezado o <= ahora+5min)")
    print(f"Banca usada          : {bankroll:.2f} USD")
    print(f"Zona horaria         : {timeutil.LABEL} ({timeutil.offset_label()})")
    if client is not None:
        usage = client.usage()
        print(
            f"Peticiones API       : {usage['peticiones_hoy']}/{usage['limite_diario']} hoy | "
            f"{usage['peticiones_mes']}/{usage['limite_mensual']} mes"
        )
        print(
            f"Cuotas de esta corrida: {usage['cuotas_corrida']}/"
            f"{usage['tope_cuotas_corrida']} (tope por ejecucion)"
        )
    if af_client is not None:
        af_usage = af_client.usage()
        print(
            f"API-Football         : {af_usage['peticiones_hoy']}/{af_usage['limite_diario']} hoy | "
            f"{af_usage['cuotas_corrida']}/{af_usage['tope_cuotas_corrida']} cuotas esta corrida"
        )
    pendientes = db.stats()["pendientes"]
    print(f"Apuestas pendientes  : {pendientes:.0f} (abre el dashboard para liquidarlas)")
    print("=" * 64)


# ---------------------------------------------------------------------------
# Comandos auxiliares
# ---------------------------------------------------------------------------
def show_usage() -> int:
    client = OddsPapiClient()
    usage = client.usage()
    print("Presupuesto de peticiones a OddsPapi")
    for key, value in usage.items():
        print(f"{key:20s}: {value}")

    # Fuente paralela: su contador es independiente del de OddsPapi.
    if config.APIFOOTBALL_ENABLED and config.APIFOOTBALL_API_KEY:
        af_client = ApiFootballClient()
        print()
        print("Presupuesto de peticiones a API-Football")
        for key, value in af_client.usage().items():
            print(f"{key:20s}: {value}")
    return 0


def show_stats() -> int:
    with SignalDB() as db:
        stats = db.stats(config.BANKROLL_INICIAL)
        print("Metricas del historial")
        print("-" * 40)
        print(f"Banca inicial        : {stats['bankroll_inicial']:.2f} USD")
        print(f"Banca actual         : {stats['banca_actual']:.2f} USD")
        print(f"Beneficio neto       : {stats['neto']:+.2f} USD")
        print(f"Senales totales      : {stats['total_senales']:.0f}")
        print(f"Pendientes           : {stats['pendientes']:.0f}")
        print(f"Ganadas / Perdidas   : {stats['ganadas']:.0f} / {stats['perdidas']:.0f}")
        print(f"Nulas                : {stats['nulas']:.0f}")
        print(f"Turnover             : {stats['turnover']:.2f} USD")
        print(f"Yield                : {stats['yield']:+.2f}%")
        print(f"ROI                  : {stats['roi']:+.2f}%")
        print(f"Acierto              : {stats['acierto']:.2f}%")
        print(f"Stake pendiente      : {stats['stake_pendiente']:.2f} USD")
    return 0


def settle_only() -> int:
    """Ejecuta unicamente la auto-liquidacion de pendientes con API-Football."""
    if not config.APIFOOTBALL_ENABLED:
        logger.error("Auto-liquidacion: API-Football esta desactivada.")
        return 2
    if not config.APIFOOTBALL_API_KEY:
        logger.error("Auto-liquidacion: falta APIFOOTBALL_API_KEY.")
        return 2

    db = SignalDB()
    try:
        summary = AutoSettler(db=db).run()
        print()
        print("=" * 64)
        print("AUTO-LIQUIDACION DE PENDIENTES")
        print("=" * 64)
        if not summary["resultados"]:
            print("No hay apuestas pendientes vencidas que revisar.")
        for item in summary["resultados"]:
            ganancia = item.get("ganancia")
            ganancia_text = (
                f"{float(ganancia):+.2f} USD" if ganancia is not None else "-"
            )
            print(
                f"id {item['id']:>3} | {item['estado']:<9} | "
                f"{item['partido']} | {item['mercado']} | "
                f"{ganancia_text} | {item['motivo']}"
            )
        print("-" * 64)
        print(
            f"Revisadas: {summary['revisadas']} | "
            f"Liquidadas: {summary['liquidadas']} | "
            f"Pendientes: {summary['pendientes']} | "
            f"Sin partido: {summary['sin_partido']} | "
            f"Sin estadistica: {summary['sin_stats']} | "
            f"Errores: {summary['errores']}"
        )
        metrics = db.get_metrics()
        print(
            f"Banca actual: {metrics['banca_actual']:.2f} USD "
            f"({metrics['neto']:+.2f} USD | Yield {metrics['yield']:+.2f}%)"
        )
        if metrics.get("stake_pendiente", 0) > 0:
            print(
                f"Stake pendiente: {metrics['stake_pendiente']:.2f} USD "
                f"({int(metrics['pendientes'])} pendiente(s))"
            )
        if summary["liquidadas"]:
            notifier = NtfyNotifier()
            if notifier.configured:
                notifier.send_settlement_summary(summary, metrics)
        return 0
    finally:
        db.close()


def test_notification() -> int:
    from notifier import main as notifier_main

    return notifier_main(["--test"])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Detector de apuestas de valor (+EV) 1xBet vs Pinnacle",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Ejemplos:\n"
            "  python3 main.py --demo --dry-run      # probar sin API ni push\n"
            "  python3 main.py                       # escaneo real\n"
            "  python3 main.py --test-notify         # probar el iPhone\n"
        ),
    )
    parser.add_argument("--demo", action="store_true", help="Usa cuotas de ejemplo (no consume API)")
    parser.add_argument("--dry-run", action="store_true", help="No guarda en DB ni envia notificaciones")
    parser.add_argument("--no-notify", action="store_true", help="No envia push (si guarda en DB)")
    parser.add_argument("--no-ai", action="store_true", help="No llama a OpenRouter")
    parser.add_argument(
        "--no-apifootball",
        action="store_true",
        help="No consulta la fuente paralela API-Football (solo futbol)",
    )
    parser.add_argument("--sport", default=None, help="Deportes separados por comas: futbol,baloncesto")
    parser.add_argument("--bankroll", type=float, default=None, help="Bankroll manual para calcular stakes")
    parser.add_argument("--test-notify", action="store_true", help="Envia una notificacion de prueba")
    parser.add_argument("--usage", action="store_true", help="Muestra el presupuesto de peticiones")
    parser.add_argument("--stats", action="store_true", help="Muestra metricas del historial")
    parser.add_argument(
        "--settle-only",
        action="store_true",
        help="Solo auto-liquida pendientes con API-Football (no busca cuotas)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Log detallado")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    configure_logging(args.verbose)

    if args.test_notify:
        return test_notification()
    if args.usage:
        return show_usage()
    if args.stats:
        return show_stats()
    if args.settle_only:
        return settle_only()

    logger.info("=== Inicio del escaneo (%s) ===", "DEMO" if args.demo else "REAL")
    return run_scan(args)


if __name__ == "__main__":  # pragma: no cover
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrumpido por el usuario.")
        raise SystemExit(130)
