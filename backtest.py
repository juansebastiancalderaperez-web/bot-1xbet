#!/usr/bin/env python3
"""
backtest.py
===========
Validacion historica de la estrategia +EV del bot con datos gratuitos.

Fuente: Football-Data.co.uk (resultados + cuotas de cierre en CSV)
    https://www.football-data.co.uk/mmz4281/{temporada}/{liga}.csv
    Ligas por defecto: E0 (Premier League), SP1 (LaLiga), I1 (Serie A) y
    D1 (Bundesliga); temporadas 2024/2025 (2425) y 2025/2026 (2526).
    Los CSV se cachean en data/backtest_cache/ y no se vuelven a descargar
    (usa --refresh para forzarlo o --offline para no tocar la red).

Que hace, partido a partido:
    1. Lee las cuotas de Pinnacle (PSH/PSD/PSA), las cuotas maximas del
       mercado (MaxH/MaxD/MaxA) como aproximacion a la casa blanda y el
       resultado real (FTR = H/D/A). Ojo: en Football-Data esas columnas son
       PRE-CIERRE; las de cierre real llevan una "C" (PSCH/PSCD/PSCA,
       MaxCH/MaxCD/MaxCA) y se usan con --closing.
    2. Quita el margen de Pinnacle con devigging PROPORCIONAL, con la misma
       funcion que usa el bot en vivo (math_engine.devig_multiplicative).
    3. Calcula el EV de cada resultado con la cuota maxima y se queda con el
       de mayor EV, aplicando los parametros reales de config.py: EV minimo
       (3%), Kelly fraccionado (0.25), stake maximo (2% de la banca) y cuotas
       dentro de los limites de cordura.
    4. Simula CRONOLOGICAMENTE: el stake se calcula con la banca del momento
       (interes compuesto) y el resultado real liquida la apuesta, de modo que
       la banca evoluciona como lo haria el bot.
    5. Imprime el resumen: partidos analizados, apuestas, ganadas/perdidas,
       acierto, banca final, beneficio neto, Yield, ROI y maximo drawdown.

Uso:
    python3 backtest.py                      # descarga (si falta) y simula
    python3 backtest.py --closing            # usa cuotas de cierre reales
    python3 backtest.py --max-odds 3         # descarta longshots
    python3 backtest.py --price avg          # con la cuota media (control)
    python3 backtest.py --price b365         # con las cuotas de Bet365 (control)
    python3 backtest.py --closing --price b365   # cierre en una casa real
    python3 backtest.py --refresh            # vuelve a descargar los CSV
    python3 backtest.py --offline            # solo cache local, sin red
    python3 backtest.py --selftest           # solo validacion del motor
    python3 backtest.py --leagues E0,SP1 --seasons 2425 --bankroll 500

Al arrancar siempre corre una validacion rapida de devig, EV y simulacion
(sin red y en menos de un segundo): si el motor de calculo esta roto, avisa
antes de descargar nada.
"""

from __future__ import annotations

import argparse
import csv
import io
import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import config
import math_engine

logger = logging.getLogger("backtest")

# ---------------------------------------------------------------------------
# Fuente de datos
# ---------------------------------------------------------------------------
# Codigo de division de Football-Data.co.uk -> nombre legible.
LEAGUES: Dict[str, str] = {
    "E0": "Premier League",
    "SP1": "LaLiga",
    "I1": "Serie A",
    "D1": "Bundesliga",
}

# Codigo de temporada de la web -> etiqueta.
SEASON_LABELS: Dict[str, str] = {
    "2425": "2024/2025",
    "2526": "2025/2026",
}

FTR_TO_OUTCOME: Dict[str, str] = {"H": "HOME", "D": "DRAW", "A": "AWAY"}
OUTCOME_LABELS: Dict[str, str] = {"HOME": "Local", "DRAW": "Empate", "AWAY": "Visitante"}

# Las fechas del CSV vienen como dd/mm/aaaa (o dd/mm/aa en archivos viejos).
DATE_FORMATS: Tuple[str, ...] = ("%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d")
USER_AGENT = "bot-1xbet-backtest/1.0 (+python-urllib)"


def column_map(
    closing: bool = False, price: str = "max"
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Columnas (Pinnacle de referencia, precio de ejecucion).

    Football-Data publica las cuotas PRE-CIERRE en PS*/Max*/Avg* y las de
    CIERRE con una "C" extra (PSCH/PSCD/PSCA, MaxCH..., AvgCH...), segun sus
    propias notas. Por defecto se usan las pre-cierre (PSH/PSD/PSA y
    MaxH/MaxD/MaxA), que son las que indica el enunciado; con ``--closing`` se
    usan las de cierre.

    ``price`` elige el precio de ejecucion: "max" = cuota maxima del mercado
    (aproximacion a la casa blanda), "avg" = media del mercado y "b365" =
    Bet365, una casa real y concreta. Los dos ultimos son controles de cordura:
    "max" no se consigue en todas las apuestas, asi que si con "avg"/"b365" no
    aparece valor, la ventaja dependia de acertar siempre la mejor cuota.
    """
    suffix = "C" if closing else ""
    pinnacle = {"HOME": f"PS{suffix}H", "DRAW": f"PS{suffix}D", "AWAY": f"PS{suffix}A"}
    prefix = {"avg": "Avg", "b365": "B365"}.get(price, "Max")
    ejecucion = {"HOME": f"{prefix}{suffix}H", "DRAW": f"{prefix}{suffix}D", "AWAY": f"{prefix}{suffix}A"}
    return pinnacle, ejecucion


# ---------------------------------------------------------------------------
# Modelo de datos
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Match:
    """Un partido con cuotas de cierre completas y su resultado real."""

    fecha: date
    liga: str
    temporada: str
    local: str
    visitante: str
    resultado: str              # "H" | "D" | "A"
    pinnacle: Dict[str, float]       # HOME / DRAW / AWAY (referencia sin margen)
    cuotas_mercado: Dict[str, float]  # HOME / DRAW / AWAY (precio de ejecucion)

    @property
    def label(self) -> str:
        return f"{self.local} vs {self.visitante}"

    @property
    def outcome_real(self) -> str:
        return FTR_TO_OUTCOME[self.resultado]


@dataclass
class Bet:
    """Una apuesta simulada."""

    fecha: date
    liga: str
    temporada: str
    partido: str
    lado: str                    # HOME / DRAW / AWAY
    cuota: float                 # cuota tomada (maxima del mercado)
    cuota_pinnacle: float        # cuota de referencia
    probabilidad: float          # probabilidad deviggeada
    ev: float                    # en tanto por uno
    stake: float
    acertada: bool
    ganancia: float              # neta: stake*(cuota-1) si acierta, -stake si no
    banca_antes: float
    banca_despues: float


@dataclass
class Stats:
    """Resultado agregado de la simulacion."""

    banca_inicial: float = 0.0
    banca_final: float = 0.0
    partidos: int = 0                 # partidos con cuotas de cierre utiles
    sin_cuotas: int = 0               # filas descartadas por falta de datos
    max_drawdown: float = 0.0         # en % sobre el pico de banca
    max_drawdown_usd: float = 0.0
    apuestas: List[Bet] = field(default_factory=list)

    # -- derivados ----------------------------------------------------------
    @property
    def ganadas(self) -> int:
        return sum(1 for bet in self.apuestas if bet.acertada)

    @property
    def perdidas(self) -> int:
        return sum(1 for bet in self.apuestas if not bet.acertada)

    @property
    def resueltas(self) -> int:
        return self.ganadas + self.perdidas

    @property
    def acierto_pct(self) -> float:
        return self.ganadas / self.resueltas * 100.0 if self.resueltas else 0.0

    @property
    def turnover(self) -> float:
        return sum(bet.stake for bet in self.apuestas)

    @property
    def neto(self) -> float:
        return self.banca_final - self.banca_inicial

    @property
    def yield_pct(self) -> float:
        return self.neto / self.turnover * 100.0 if self.turnover else 0.0

    @property
    def roi_pct(self) -> float:
        return self.neto / self.banca_inicial * 100.0 if self.banca_inicial else 0.0

    @property
    def ev_medio_pct(self) -> float:
        if not self.apuestas:
            return 0.0
        return sum(bet.ev for bet in self.apuestas) / len(self.apuestas) * 100.0

    @property
    def cuota_media(self) -> float:
        if not self.apuestas:
            return 0.0
        return sum(bet.cuota for bet in self.apuestas) / len(self.apuestas)

    @property
    def cuota_mediana(self) -> float:
        if not self.apuestas:
            return 0.0
        cuotas = sorted(bet.cuota for bet in self.apuestas)
        mitad = len(cuotas) // 2
        if len(cuotas) % 2:
            return cuotas[mitad]
        return (cuotas[mitad - 1] + cuotas[mitad]) / 2.0

    def seleccion(self) -> Dict[str, int]:
        """Reparto de apuestas por resultado (Local / Empate / Visitante)."""
        cuenta = {side: 0 for side in OUTCOME_LABELS}
        for bet in self.apuestas:
            cuenta[bet.lado] = cuenta.get(bet.lado, 0) + 1
        return cuenta

    def por_liga(self) -> Dict[str, Dict[str, float]]:
        """Resumen por liga: apuestas, acierto, neto y yield."""
        datos: Dict[str, Dict[str, float]] = {}
        for bet in self.apuestas:
            fila = datos.setdefault(bet.liga, {"apuestas": 0, "ganadas": 0, "stake": 0.0, "neto": 0.0})
            fila["apuestas"] += 1
            fila["ganadas"] += 1 if bet.acertada else 0
            fila["stake"] += bet.stake
            fila["neto"] += bet.ganancia
        for fila in datos.values():
            fila["acierto"] = (fila["ganadas"] / fila["apuestas"] * 100.0) if fila["apuestas"] else 0.0
            fila["yield"] = (fila["neto"] / fila["stake"] * 100.0) if fila["stake"] else 0.0
        return datos


# ---------------------------------------------------------------------------
# Lectura de datos
# ---------------------------------------------------------------------------
def parse_date(raw: Any) -> Optional[date]:
    """Fecha del CSV (dd/mm/aaaa, dd/mm/aa o ISO). None si no es valida."""
    text = str(raw or "").strip()
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_price(raw: Any) -> Optional[float]:
    """Cuota del CSV como float, descartando vacias y fuera de rango.

    Se usa la banda de REFERENCIA (ancha), no la de ejecucion: aqui las cuotas
    son precios de mercado (Pinnacle y Max) y recortarlas con MAX_ODDS
    eliminaria la mayor parte de la muestra. El tope de cuota del bot en vivo se
    aplica aparte con ``--max-odds`` / ``config.MAX_ODDS``.
    """
    text = str(raw or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        price = float(text)
    except ValueError:
        return None
    if price <= 1.0 or price > config.MAX_REFERENCE_ODDS:
        return None
    return price


def parse_matches(
    csv_text: str, liga: str, temporada: str, closing: bool = False, price: str = "max"
) -> Tuple[List[Match], int]:
    """Extrae los partidos con cuotas completas y resultado.

    Devuelve (partidos, descartados). Se descartan las filas sin fecha, sin
    resultado (FTR) o a las que les falta alguna de las 3 cuotas de Pinnacle o
    de las maximas del mercado (tipicamente partidos aun sin cuotas).
    """
    col_pinnacle, col_max = column_map(closing, price)
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    matches: List[Match] = []
    descartados = 0

    for raw in reader:
        fecha = parse_date(raw.get("Date"))
        resultado = str(raw.get("FTR") or "").strip().upper()
        if fecha is None or resultado not in FTR_TO_OUTCOME:
            descartados += 1
            continue

        pinnacle = {side: parse_price(raw.get(col)) for side, col in col_pinnacle.items()}
        maximas = {side: parse_price(raw.get(col)) for side, col in col_max.items()}
        if any(value is None for value in pinnacle.values()) or any(
            value is None for value in maximas.values()
        ):
            descartados += 1
            continue

        matches.append(
            Match(
                fecha=fecha,
                liga=liga,
                temporada=temporada,
                local=str(raw.get("HomeTeam") or "").strip(),
                visitante=str(raw.get("AwayTeam") or "").strip(),
                resultado=resultado,
                pinnacle={side: float(value) for side, value in pinnacle.items()},  # type: ignore[arg-type]
                cuotas_mercado={side: float(value) for side, value in maximas.items()},  # type: ignore[arg-type]
            )
        )

    return matches, descartados


def cache_path(liga: str, temporada: str) -> Path:
    return config.BACKTEST_CACHE_DIR / f"{liga}_{temporada}.csv"


def _http_get(url: str) -> Optional[str]:
    """Descarga el CSV con requests si esta instalado o con urllib si no."""
    try:
        import requests  # opcional: el script debe funcionar tambien sin el
    except ImportError:
        requests = None  # type: ignore[assignment]

    if requests is not None:
        try:
            response = requests.get(
                url, timeout=config.REQUEST_TIMEOUT, headers={"User-Agent": USER_AGENT}
            )
        except requests.RequestException as exc:
            logger.warning("Fallo de red descargando %s: %s", url, exc)
            return None
        if response.status_code == 404:
            logger.warning("No existe %s (404): temporada no publicada.", url)
            return None
        if response.status_code != 200:
            logger.warning("HTTP %s descargando %s", response.status_code, url)
            return None
        return response.content.decode("utf-8-sig", errors="replace")

    from urllib.error import HTTPError, URLError
    from urllib.request import Request, urlopen

    try:
        request = Request(url, headers={"User-Agent": USER_AGENT})
        with urlopen(request, timeout=config.REQUEST_TIMEOUT) as response:  # noqa: S310
            charset = response.headers.get_content_charset() or "utf-8-sig"
            return response.read().decode(charset, errors="replace")
    except HTTPError as exc:
        if exc.code == 404:
            logger.warning("No existe %s (404): temporada no publicada.", url)
        else:
            logger.warning("HTTP %s descargando %s", exc.code, url)
    except (URLError, OSError) as exc:
        logger.warning("Fallo de red descargando %s: %s", url, exc)
    return None


def load_csv(
    liga: str, temporada: str, refresh: bool = False, offline: bool = False
) -> Optional[str]:
    """Devuelve el CSV desde cache local o lo descarga y cachea."""
    path = cache_path(liga, temporada)

    if path.exists() and not refresh:
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            logger.warning("No se pudo leer la cache %s: %s", path, exc)
        else:
            if text.strip():
                logger.debug("Cache local: %s", path.name)
                return text

    if offline:
        logger.warning("Sin cache para %s y modo --offline activo.", path.name)
        return None

    url = config.BACKTEST_URL.format(season=temporada, league=liga)
    text = _http_get(url)
    if not text:
        return None

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        logger.warning("No se pudo guardar %s: %s", path, exc)
    return text


# ---------------------------------------------------------------------------
# Simulacion
# ---------------------------------------------------------------------------
def simulate(
    matches: Sequence[Match],
    banca_inicial: float,
    max_odds_cap: Optional[float] = None,
) -> Stats:
    """Recorre los partidos en orden cronologico y simula la banca.

    Por cada partido se evalua el 1X2 completo (devig de Pinnacle + EV con la
    cuota maxima) usando ``math_engine.evaluate_market``, exactamente igual
    que el bot en vivo: mismo EV minimo, mismo Kelly y mismo tope de stake.
    Se apuesta solo a la mejor oportunidad del partido (las tres son
    mutuamente excluyentes) y el stake sale de la banca del momento.

    ``max_odds_cap`` es el tope de cuota de 1xBet (el mismo filtro que aplica el
    bot en vivo). Si es ``None`` se usa ``config.MAX_ODDS`` (3.0 por defecto), de
    forma que el informe reproduce la estrategia realmente desplegada; con un
    valor <= 0 se desactiva el tope (muestra historica sin filtro).
    """
    stats = Stats(banca_inicial=float(banca_inicial), banca_final=float(banca_inicial))
    banca = float(banca_inicial)
    pico = banca

    for match in sorted(matches, key=lambda item: item.fecha):
        stats.partidos += 1

        oportunidades = math_engine.evaluate_market(
            match.pinnacle,
            match.cuotas_mercado,
            banca,
            market_key="h2h",
            max_odds=max_odds_cap,
        )
        if not oportunidades:
            continue

        mejor = oportunidades[0]  # la de mayor EV (evaluate_market ya ordena)
        stake = float(mejor.stake)
        if stake <= 0 or stake > banca:
            continue

        acertada = mejor.outcome == match.outcome_real
        ganancia = stake * (mejor.xbet_price - 1.0) if acertada else -stake

        banca_antes = banca
        banca += ganancia
        pico = max(pico, banca)
        if pico > 0:
            drawdown = (pico - banca) / pico * 100.0
            if drawdown > stats.max_drawdown:
                stats.max_drawdown = drawdown
                stats.max_drawdown_usd = pico - banca

        stats.apuestas.append(
            Bet(
                fecha=match.fecha,
                liga=match.liga,
                temporada=match.temporada,
                partido=match.label,
                lado=mejor.outcome,
                cuota=mejor.xbet_price,
                cuota_pinnacle=mejor.pinnacle_price,
                probabilidad=mejor.fair_probability,
                ev=mejor.ev,
                stake=stake,
                acertada=acertada,
                ganancia=ganancia,
                banca_antes=banca_antes,
                banca_despues=banca,
            )
        )

    stats.banca_final = banca
    return stats


def max_drawdown_pct(equity: Sequence[float]) -> float:
    """Maximo drawdown (%) de una curva de banca: mayor caida desde un pico."""
    pico = float("-inf")
    peor = 0.0
    for valor in equity:
        pico = max(pico, valor)
        if pico > 0:
            peor = max(peor, (pico - valor) / pico * 100.0)
    return peor


# ---------------------------------------------------------------------------
# Informe
# ---------------------------------------------------------------------------
def print_report(
    stats: Stats,
    ligas: Sequence[str],
    temporadas: Sequence[str],
    params: Mapping[str, Any],
) -> None:
    """Resumen legible del backtest en consola."""
    ancho = 64
    nombres_ligas = ", ".join(f"{LEAGUES.get(c, c)} ({c})" for c in ligas)
    nombres_temps = ", ".join(SEASON_LABELS.get(t, t) for t in temporadas)

    print()
    print("=" * ancho)
    print(f"BACKTEST +EV  |  Football-Data.co.uk ({params['timing']})")
    print("=" * ancho)
    print(f"Ligas             : {nombres_ligas}")
    print(f"Temporadas        : {nombres_temps}")
    print(f"Cuotas de Pinnacle: {params['cuotas']}")
    cap = params.get("max_odds_cap")
    if cap is None:
        print(
            f"Tope de cuota 1xBet: {config.MAX_ODDS:.2f} (MAX_ODDS de config, "
            "igual que el bot en vivo)"
        )
    elif cap <= 0:
        print("Tope de cuota 1xBet: sin tope (muestra historica completa)")
    else:
        print(f"Tope de cuota 1xBet: {cap:.2f}")
    if params.get("precio"):
        print(f"Precio ejecucion  : {params['precio']}")
    print(f"Banca inicial     : {stats.banca_inicial:>10,.2f} USD")
    print(
        f"Parametros        : EV>={params['min_ev'] * 100:.1f}%  "
        f"Kelly={params['kelly']:.2f}  "
        f"stake<={params['max_stake_pct'] * 100:.1f}% de la banca"
    )
    print("-" * ancho)
    print(f"Partidos leidos          : {stats.partidos + stats.sin_cuotas:>8,d}")
    print(f"Partidos analizados      : {stats.partidos:>8,d}  (con cuotas utiles)")
    print(f"Descartados sin cuotas   : {stats.sin_cuotas:>8,d}  (o sin fecha/resultado)")
    print(f"Apuestas realizadas      : {len(stats.apuestas):>8,d}")
    print(f"Ganadas / Perdidas       : {stats.ganadas:>6,d} / {stats.perdidas:>5,d}")
    print(f"Porcentaje de acierto    : {stats.acierto_pct:>8.2f}%")
    print(f"Cuota media / mediana    : {stats.cuota_media:>8.2f} / {stats.cuota_mediana:>6.2f}")
    print(f"EV medio de las apuestas : {stats.ev_medio_pct:>+8.2f}%")
    seleccion = stats.seleccion()
    print(
        f"Seleccion (L/E/V)        : {seleccion['HOME']:>5,d} / {seleccion['DRAW']:>4,d} / "
        f"{seleccion['AWAY']:>4,d}"
    )
    print(f"Turnover (dinero movido) : {stats.turnover:>10,.2f} USD")
    print("-" * ancho)
    print(f"Banca final              : {stats.banca_final:>10,.2f} USD")
    print(f"Beneficio neto           : {stats.neto:>+10,.2f} USD")
    print(f"Yield                    : {stats.yield_pct:>+10.2f}%  (neto / turnover)")
    print(f"ROI                      : {stats.roi_pct:>+10.2f}%  (neto / banca inicial)")
    print(
        f"Maximo drawdown          : {-stats.max_drawdown:>10.2f}%  "
        f"(-{stats.max_drawdown_usd:,.2f} USD desde el pico)"
    )

    desglose = stats.por_liga()
    if len(desglose) > 1:
        print("-" * ancho)
        print(f"{'Liga':<16}{'Aps':>6}{'Acierto':>9}{'Neto':>12}{'Yield':>9}")
        for liga, fila in sorted(desglose.items()):
            print(
                f"{LEAGUES.get(liga, liga):<16}"
                f"{fila['apuestas']:>6.0f}"
                f"{fila['acierto']:>8.1f}%"
                f"{fila['neto']:>+12.2f}"
                f"{fila['yield']:>+8.1f}%"
            )

    print("=" * ancho)
    veredicto = "RENTABLE" if stats.neto > 0 else "NO RENTABLE"
    print(
        f"Veredicto: {veredicto} con estos parametros "
        f"({stats.neto:+,.2f} USD, yield {stats.yield_pct:+.2f}%)."
    )
    if stats.apuestas and stats.ev_medio_pct > 0 and stats.yield_pct < 0:
        print("Aviso: el EV teorico medio es positivo pero el resultado real no. La")
        print("cuota maxima del mercado no siempre esta disponible y ademas infla el")
        print("valor aparente de las cuotas altas (sesgo favorito-longshot).")
    if str(params.get("precio", "")).startswith("maxima"):
        print("Recuerda: se usa la cuota MAXIMA del mercado; si tu casa no paga esa")
        print("cuota, el resultado real sera peor.")
    print("Muestra pequena: no es una promesa de rentabilidad futura.")
    print()


# ---------------------------------------------------------------------------
# Validacion rapida del motor (sin red)
# ---------------------------------------------------------------------------
_SELFTEST_CSV = """Date,HomeTeam,AwayTeam,FTR,PSH,PSD,PSA,MaxH,MaxD,MaxA
16/08/2024,Man United,Fulham,H,2.00,3.50,4.20,2.25,3.40,4.00
17/08/2024,Arsenal,Chelsea,D,2.00,3.50,4.20,2.25,3.40,4.00
18/08/2024,Betis,Sevilla,H,2.00,3.50,4.20,2.25,3.40,4.00
19/08/2024,Sin,Cuotas,H,,,,,1.90,3.40,4.00
"""


def _selftest() -> None:
    """Comprueba devig, EV y simulacion con numeros conocidos."""
    # 1. Fechas y cuotas
    assert parse_date("16/08/2024") == date(2024, 8, 16)
    assert parse_date("16/08/24") == date(2024, 8, 16)
    assert parse_date("") is None and parse_date("32/13/2024") is None
    assert parse_price("2.25") == 2.25 and parse_price("") is None
    assert parse_price("0.5") is None and parse_price("N/A") is None

    # 2. Lectura del CSV: 3 filas validas y 1 descartada (sin cuotas)
    matches, descartados = parse_matches(_SELFTEST_CSV, "E0", "2425")
    assert len(matches) == 3 and descartados == 1, (len(matches), descartados)
    primero = matches[0]
    assert primero.pinnacle == {"HOME": 2.00, "DRAW": 3.50, "AWAY": 4.20}
    assert primero.cuotas_mercado == {"HOME": 2.25, "DRAW": 3.40, "AWAY": 4.00}
    assert primero.resultado == "H" and primero.label == "Man United vs Fulham"

    # 3. Devig proporcional + EV (los mismos numeros que math_engine)
    probs = math_engine.devig_multiplicative(primero.pinnacle)
    assert abs(sum(probs.values()) - 1.0) < 1e-9
    assert abs(probs["HOME"] - 0.4884) < 1e-3, probs["HOME"]
    assert abs(math_engine.expected_value(probs["HOME"], 2.25) - 0.0988) < 1e-3

    # 4. Stake: Kelly 0.25 con tope del 2% sobre 500 USD -> 10 USD
    assert math_engine.calculate_stake(probs["HOME"], 2.25, 500.0) == 10

    # 5. Simulacion cronologica: gana (+12.50), pierde (-10) y gana (+12.50)
    stats = simulate(matches, 500.0)
    assert stats.partidos == 3, stats.partidos
    assert len(stats.apuestas) == 3, len(stats.apuestas)
    assert stats.ganadas == 2 and stats.perdidas == 1, (stats.ganadas, stats.perdidas)
    assert [bet.stake for bet in stats.apuestas] == [10.0, 10.0, 10.0]
    assert [round(bet.ganancia, 2) for bet in stats.apuestas] == [12.5, -10.0, 12.5]
    assert abs(stats.banca_final - 515.0) < 1e-6, stats.banca_final
    assert abs(stats.neto - 15.0) < 1e-6, stats.neto
    assert abs(stats.turnover - 30.0) < 1e-6, stats.turnover
    assert abs(stats.yield_pct - 50.0) < 1e-6, stats.yield_pct
    assert abs(stats.roi_pct - 3.0) < 1e-6, stats.roi_pct
    assert abs(stats.acierto_pct - 66.666666) < 1e-3, stats.acierto_pct
    # Pico 512.50 -> valle 502.50: drawdown de 1.9512%
    assert abs(stats.max_drawdown - 1.95122) < 1e-3, stats.max_drawdown

    # 6. Funcion de drawdown aislada y caso de curva que solo sube
    assert abs(max_drawdown_pct([500, 520, 480, 560]) - 7.6923) < 1e-3
    assert max_drawdown_pct([500, 510, 520]) == 0.0
    assert max_drawdown_pct([]) == 0.0

    # 7. Una cuota sin valor (Pinnacle = maxima) no genera apuestas
    sin_valor = Match(
        fecha=date(2024, 8, 20), liga="E0", temporada="2425",
        local="A", visitante="B", resultado="H",
        pinnacle={"HOME": 2.00, "DRAW": 3.50, "AWAY": 4.20},
        cuotas_mercado={"HOME": 2.00, "DRAW": 3.50, "AWAY": 4.20},
    )
    assert math_engine.evaluate_market(sin_valor.pinnacle, sin_valor.cuotas_mercado, 500.0) == []
    assert simulate([sin_valor], 500.0).apuestas == []

    print("backtest: motor verificado OK (devig, EV, Kelly, simulacion y drawdown)")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backtest de la estrategia +EV con datos de Football-Data.co.uk",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--leagues", default=",".join(config.BACKTEST_LEAGUES),
        help="Ligas (codigos de Football-Data separados por comas)",
    )
    parser.add_argument(
        "--seasons", default=",".join(config.BACKTEST_SEASONS),
        help="Temporadas (2425 = 2024/2025, 2526 = 2025/2026)",
    )
    parser.add_argument(
        "--bankroll", type=float, default=config.BANKROLL_INICIAL,
        help="Banca inicial en USD",
    )
    parser.add_argument(
        "--closing", action="store_true",
        help="Usa las cuotas de CIERRE (PSCH/PSCD/PSCA y MaxCH/MaxCD/MaxCA) "
             "en lugar de las pre-cierre PS*/Max*",
    )
    parser.add_argument(
        "--price", choices=("max", "avg", "b365"), default="max",
        help="Precio de ejecucion: max = maxima del mercado, avg = media y "
             "b365 = Bet365 (controles de cordura)",
    )
    parser.add_argument(
        "--max-odds", type=float, default=None, dest="max_odds",
        help="Tope de cuota de 1xBet; descarta senales por encima. Por defecto "
             "usa MAX_ODDS de config.py (3.0, igual que el bot en vivo); 0 = sin tope",
    )
    parser.add_argument(
        "--refresh", action="store_true", help="Ignora la cache y vuelve a descargar"
    )
    parser.add_argument(
        "--offline", action="store_true", help="Solo datos de data/backtest_cache/"
    )
    parser.add_argument(
        "--selftest", action="store_true", help="Solo validar el motor de calculo"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Log detallado")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(message)s",
    )

    # Validacion del motor: rapida y sin red. Si falla, mejor saberlo ya.
    _selftest()
    if args.selftest:
        return 0

    ligas = [key.strip().upper() for key in args.leagues.split(",") if key.strip()]
    temporadas = [key.strip() for key in args.seasons.split(",") if key.strip()]
    if not ligas or not temporadas:
        logger.error("Debes indicar al menos una liga y una temporada.")
        return 2

    matches: List[Match] = []
    sin_cuotas = 0
    for liga in ligas:
        if liga not in LEAGUES:
            logger.warning("Liga desconocida %r: se ignora (conocidas: %s)", liga, ", ".join(LEAGUES))
            continue
        for temporada in temporadas:
            texto = load_csv(liga, temporada, refresh=args.refresh, offline=args.offline)
            if not texto:
                logger.warning("Sin datos de %s %s.", LEAGUES[liga], SEASON_LABELS.get(temporada, temporada))
                continue
            partidos, descartados = parse_matches(
                texto, liga, temporada, closing=args.closing, price=args.price
            )
            matches.extend(partidos)
            sin_cuotas += descartados
            logger.warning(
                "%s %s: %d partidos con cuotas, %d descartados",
                LEAGUES[liga], SEASON_LABELS.get(temporada, temporada), len(partidos), descartados,
            )

    if not matches:
        logger.error(
            "No hay partidos para simular. Comprueba la conexion o borra "
            "%s y vuelve a intentarlo.", config.BACKTEST_CACHE_DIR,
        )
        return 1

    stats = simulate(matches, args.bankroll, max_odds_cap=args.max_odds)
    stats.sin_cuotas = sin_cuotas
    print_report(
        stats,
        ligas=[liga for liga in ligas if liga in LEAGUES],
        temporadas=temporadas,
        params={
            "min_ev": config.MIN_EV,
            "kelly": config.KELLY_FRACTION,
            "max_stake_pct": config.MAX_STAKE_PCT,
            "cuotas": (
                "cierre (PSCH/PSCD/PSCA, MaxCH/MaxCD/MaxCA)"
                if args.closing
                else "pre-cierre (PSH/PSD/PSA, MaxH/MaxD/MaxA)"
            ),
            "max_odds_cap": args.max_odds,
            "timing": "cuotas de cierre" if args.closing else "cuotas pre-cierre",
            "precio": {
                "avg": "media del mercado (Avg)",
                "b365": "casa concreta: Bet365",
            }.get(args.price, "maxima del mercado (Max)"),
        },
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
