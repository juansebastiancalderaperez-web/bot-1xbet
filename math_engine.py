"""
math_engine.py
==============
Nucleo cuantitativo del bot:

1. Probabilidad implicita de una cuota decimal.
2. Devigging multiplicativo: elimina el margen (overround) de Pinnacle para
   estimar la probabilidad "real" de cada resultado.
3. Valor Esperado (+EV) usando la cuota de 1xBet.
4. Criterio de Kelly fraccionado con tope de exposicion y redondeo entero.

Todas las funciones son puras y testeables (sin red, sin estado global).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence

import config


class OddsError(ValueError):
    """Cuota invalida (<= 1.0, NaN, None...)."""


# ---------------------------------------------------------------------------
# 1. Probabilidad implicita
# ---------------------------------------------------------------------------
def implied_probability(odds: float) -> float:
    """Probabilidad implicita de una cuota decimal:  p = 1 / cuota."""
    if odds is None:
        raise OddsError("cuota nula")
    try:
        odds = float(odds)
    except (TypeError, ValueError) as exc:
        raise OddsError(f"cuota no numerica: {odds!r}") from exc
    if not math.isfinite(odds) or odds <= 1.0:
        raise OddsError(f"cuota fuera de rango: {odds!r}")
    return 1.0 / odds


def overround(odds_by_outcome: Mapping[str, float]) -> float:
    """Margen de la casa: suma de probabilidades implicitas - 1 (0.05 = 5%)."""
    total = 0.0
    for price in odds_by_outcome.values():
        try:
            total += implied_probability(price)
        except OddsError:
            continue
    return total - 1.0


# ---------------------------------------------------------------------------
# 2. Devigging multiplicativo
# ---------------------------------------------------------------------------
def devig_multiplicative(odds_by_outcome: Mapping[str, float]) -> Dict[str, float]:
    """Elimina el margen de la casa repartiendo el overround proporcionalmente.

    p_real_i = (1 / cuota_i) / suma_j (1 / cuota_j)

    Es el metodo estandar (tambien llamado "normalizacion proporcional" o
    "multiplicativo") y es el que mejor se comporta con mercados de 2 y 3 vias
    cuando el margen es moderado.

    Devuelve solo los resultados con cuota valida y normaliza a 1.0.
    """
    raw: Dict[str, float] = {}
    for outcome, price in odds_by_outcome.items():
        try:
            raw[outcome] = implied_probability(price)
        except OddsError:
            continue

    total = sum(raw.values())
    if total <= 0:
        raise OddsError("no hay cuotas validas para hacer devigging")

    return {outcome: prob / total for outcome, prob in raw.items()}


def fair_odds_from_probability(probability: float) -> float:
    """Cuota justa (sin margen) para una probabilidad dada."""
    if probability <= 0:
        raise OddsError("probabilidad <= 0")
    return 1.0 / probability


# ---------------------------------------------------------------------------
# 3. Valor Esperado
# ---------------------------------------------------------------------------
def expected_value(probability: float, odds: float) -> float:
    """EV por unidad apostada:  EV = p * cuota - 1   (0.05 = +5% de valor)."""
    return probability * odds - 1.0


def expected_value_percent(probability: float, odds: float) -> float:
    """Lo mismo expresado en porcentaje."""
    return expected_value(probability, odds) * 100.0


# ---------------------------------------------------------------------------
# 4. Kelly fraccionado y stake
# ---------------------------------------------------------------------------
def kelly_fraction(probability: float, odds: float) -> float:
    """Fraccion de Kelly completa:  f* = (p*b - q) / b,  con b = cuota - 1.

    Devuelve 0 si no hay ventaja (nunca negativos: no se apuesta en contra).
    """
    b = odds - 1.0
    if b <= 0:
        return 0.0
    q = 1.0 - probability
    fraction = (probability * b - q) / b
    return max(0.0, fraction)


def calculate_stake(
    probability: float,
    odds: float,
    bankroll: float,
    kelly_fraction_value: float = config.KELLY_FRACTION,
    max_stake_pct: float = config.MAX_STAKE_PCT,
    min_stake: int = config.MIN_STAKE_USD,
) -> int:
    """Stake en USD (entero) segun Kelly fraccionado y tope de exposicion.

    Pasos:
      1. f* = Kelly completa.
      2. f  = f* * fraccion (0.25 por defecto -> "quarter Kelly").
      3. stake_bruto = f * bankroll.
      4. Tope duro: stake_bruto <= max_stake_pct * bankroll (2%).
      5. Redondeo al entero mas cercano; si queda por debajo del minimo -> 0.
    """
    if bankroll <= 0 or probability <= 0 or odds <= 1.0:
        return 0

    f_full = kelly_fraction(probability, odds)
    if f_full <= 0:
        return 0

    f_fractional = f_full * max(0.0, kelly_fraction_value)
    stake_raw = f_fractional * bankroll

    cap = max_stake_pct * bankroll
    if stake_raw > cap:
        stake_raw = cap

    stake = int(round(stake_raw))
    if stake < min_stake:
        return 0
    return stake


# ---------------------------------------------------------------------------
# Resultado del analisis de un mercado
# ---------------------------------------------------------------------------
@dataclass
class Opportunity:
    """Una apuesta de valor detectada en un resultado concreto de un mercado."""

    market_key: str
    outcome: str                    # HOME / DRAW / AWAY
    outcome_label: str              # "Local", "Empate", "Visitante"
    fair_probability: float         # probabilidad deviggeada de Pinnacle
    fair_odds: float                # 1 / fair_probability
    pinnacle_price: float
    xbet_price: float
    ev: float                       # en tanto por uno
    edge: float                     # cuota 1xBet / cuota justa - 1
    kelly_full: float
    stake_raw: float
    stake: int

    @property
    def ev_percent(self) -> float:
        return self.ev * 100.0

    @property
    def edge_percent(self) -> float:
        return self.edge * 100.0

    def as_dict(self) -> Dict[str, float | str]:
        return {
            "market_key": self.market_key,
            "outcome": self.outcome,
            "outcome_label": self.outcome_label,
            "fair_probability": self.fair_probability,
            "fair_odds": self.fair_odds,
            "pinnacle_price": self.pinnacle_price,
            "xbet_price": self.xbet_price,
            "ev": self.ev,
            "edge": self.edge,
            "kelly_full": self.kelly_full,
            "stake": self.stake,
        }


def _sanitize_price(
    price: Optional[float],
    min_odds: float = config.MIN_ODDS,
    max_odds: float = config.MAX_ODDS,
) -> Optional[float]:
    """Devuelve la cuota si es utilizable dentro de los limites indicados.

    Se usan DOS bandas distintas:
      - ejecucion (MIN_ODDS/MAX_ODDS): acota la cuota de 1xBet y descarta las
        senales por encima de MAX_ODDS (longshots con EV inflado).
      - referencia (MIN/MAX_REFERENCE_ODDS): banda ancha para Pinnacle. No se
        puede recortar aqui con MAX_ODDS porque eliminaria resultados del 1X2 y
        el devigging quedaria calculado sobre un mercado incompleto.
    """
    if price is None:
        return None
    try:
        price = float(price)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or price <= 1.0:
        return None
    if price < min_odds or price > max_odds:
        return None
    return price


def evaluate_market(
    pinnacle_prices: Mapping[str, float],
    xbet_prices: Mapping[str, float],
    bankroll: float,
    market_key: str = "h2h",
    min_ev: float = config.MIN_EV,
    kelly_fraction_value: float = config.KELLY_FRACTION,
    max_stake_pct: float = config.MAX_STAKE_PCT,
    max_odds: Optional[float] = None,
) -> List[Opportunity]:
    """Compara un mercado completo Pinnacle vs 1xBet y devuelve las oportunidades.

    - El devigging se hace SIEMPRE sobre el conjunto completo de resultados de
      Pinnacle (2 vias en baloncesto, 3 vias en futbol), no solo sobre los que
      tambien cotiza 1xBet, y usando la banda ancha de referencia
      (MIN/MAX_REFERENCE_ODDS) para no perder ningun resultado.
    - La cuota de 1xBet se valida con la banda de ejecucion: si supera el tope
      la senal se descarta automaticamente. El tope es ``max_odds`` y, si no se
      indica, ``config.MAX_ODDS`` (3.0 por defecto). Un valor <= 0 lo desactiva
      (util en el backtest para reproducir muestras sin tope).
    - Solo se devuelven resultados con ambas cuotas validas, EV >= min_ev y
      stake resultante > 0, ordenados de mayor a menor EV.
    """
    # Tope de cuota aplicado al precio de 1xBet.
    if max_odds is None:
        cap = config.MAX_ODDS
    else:
        cap = float(max_odds)
    if cap <= 0:  # sin tope explicito: solo queda la banda de referencia
        cap = config.MAX_REFERENCE_ODDS

    clean_pinnacle: Dict[str, float] = {}
    for outcome, price in pinnacle_prices.items():
        valid = _sanitize_price(
            price, config.MIN_REFERENCE_ODDS, config.MAX_REFERENCE_ODDS
        )
        if valid is not None:
            clean_pinnacle[outcome] = valid

    if len(clean_pinnacle) < 2:
        return []

    try:
        fair_probs = devig_multiplicative(clean_pinnacle)
    except OddsError:
        return []

    opportunities: List[Opportunity] = []
    for outcome, xbet_price in xbet_prices.items():
        xbet_valid = _sanitize_price(xbet_price, config.MIN_ODDS, cap)
        if xbet_valid is None or outcome not in fair_probs:
            continue

        probability = fair_probs[outcome]
        ev = expected_value(probability, xbet_valid)
        if ev < min_ev:
            continue

        fair_odds = fair_odds_from_probability(probability)
        kelly_full = kelly_fraction(probability, xbet_valid)
        stake = calculate_stake(
            probability=probability,
            odds=xbet_valid,
            bankroll=bankroll,
            kelly_fraction_value=kelly_fraction_value,
            max_stake_pct=max_stake_pct,
        )
        if stake <= 0:
            continue

        stake_raw = min(kelly_full * kelly_fraction_value * bankroll, max_stake_pct * bankroll)

        opportunities.append(
            Opportunity(
                market_key=market_key,
                outcome=outcome,
                outcome_label=config.OUTCOME_LABELS.get(outcome, outcome),
                fair_probability=probability,
                fair_odds=fair_odds,
                pinnacle_price=clean_pinnacle[outcome],
                xbet_price=xbet_valid,
                ev=ev,
                edge=xbet_valid / fair_odds - 1.0,
                kelly_full=kelly_full,
                stake_raw=stake_raw,
                stake=stake,
            )
        )

    opportunities.sort(key=lambda op: op.ev, reverse=True)
    return opportunities


def best_opportunity(opportunities: Sequence[Opportunity], min_ev: float = config.MIN_EV) -> Optional[Opportunity]:
    """La mejor oportunidad de una lista (o None)."""
    best: Optional[Opportunity] = None
    for op in opportunities:
        if op.ev < min_ev:
            continue
        if best is None or op.ev > best.ev:
            best = op
    return best


# ---------------------------------------------------------------------------
# Autotest:  python3 math_engine.py
# ---------------------------------------------------------------------------
def _selftest() -> None:
    # Pinnacle 3 vias con 4.2% de margen; 1xBet paga de mas en el local.
    pinnacle = {"HOME": 2.00, "DRAW": 3.50, "AWAY": 4.20}
    xbet = {"HOME": 2.25, "DRAW": 3.40, "AWAY": 4.00}

    probs = devig_multiplicative(pinnacle)
    assert abs(sum(probs.values()) - 1.0) < 1e-9, "las probabilidades deben sumar 1"
    assert abs(overround(pinnacle) - 0.0238) < 0.001, overround(pinnacle)

    # p(HOME) = 0.5 / (0.5 + 0.2857 + 0.2381) = 0.4884
    assert abs(probs["HOME"] - 0.4884) < 0.001, probs["HOME"]

    ev_home = expected_value(probs["HOME"], 2.25)
    assert abs(ev_home - 0.0988) < 0.001, ev_home

    stake = calculate_stake(probs["HOME"], 2.25, 500)
    # f* = 0.0988 / 1.25 = 0.0791 -> f = 0.0198 -> 9.9 USD -> 10 (sin tocar el tope 2%)
    assert stake == 10, stake

    # La cuota 2.00 de Pinnacle no genera valor (es justo la de referencia).
    ops = evaluate_market(pinnacle, xbet, 500)
    assert len(ops) == 1 and ops[0].outcome == "HOME", [o.outcome for o in ops]
    assert ops[0].stake == stake

    # El devig se calculo con los TRES resultados de Pinnacle aunque el tope de
    # ejecucion sea 3.0. Si MAX_ODDS recortara la referencia, p(HOME) seria 1.0
    # y el devigging estaria roto (aqui detectaria el fallo).
    assert abs(ops[0].fair_probability - 0.4884) < 0.001, ops[0].fair_probability

    # Tope de cuota de 1xBet: una cuota alta con EV positivo se descarta...
    caro = max(1.5 * max(config.MAX_ODDS, 2.0), 4.5)
    assert expected_value(probs["AWAY"], caro) > config.MIN_EV, "deberia ser senal"
    assert evaluate_market(
        pinnacle, {"HOME": 1.90, "DRAW": 3.30, "AWAY": caro}, 500
    ) == [], "el tope MAX_ODDS no descarto la cuota alta"
    # ...y reaparece si se sube el tope (o se desactiva con 0).
    con_tope_alto = evaluate_market(
        pinnacle, {"HOME": 1.90, "DRAW": 3.30, "AWAY": caro}, 500, max_odds=caro + 1
    )
    assert [op.outcome for op in con_tope_alto] == ["AWAY"], [
        op.outcome for op in con_tope_alto
    ]

    # Kelly fraccionado nunca supera el 2% del bankroll, aunque el EV sea enorme.
    big = calculate_stake(0.95, 10.0, 1000)
    assert big == 20, big

    # Cuotas invalidas se descartan sin romper.
    assert evaluate_market({"HOME": 0.5, "AWAY": 1.9}, {"HOME": 3.0, "AWAY": 1.9}, 500) == []

    print("math_engine: todos los tests OK")
    print(f"  Overround Pinnacle : {overround(pinnacle) * 100:.2f}%")
    print(f"  p(HOME) deviggeada : {probs['HOME'] * 100:.2f}%")
    print(f"  EV con cuota 2.25  : +{ev_home * 100:.2f}%")
    print(f"  Stake (banca 500)  : {stake} USD")


if __name__ == "__main__":  # pragma: no cover
    _selftest()
