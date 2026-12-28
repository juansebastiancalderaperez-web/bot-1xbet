"""
team_names.py
=============
Normalizacion de nombres de equipos y comparacion de eventos entre fuentes.

OddsPapi y API-Football usan alias distintos para el mismo club:
    Sabah Masazir vs FC Barcelona  ~  Sabah FA vs Barcelona
    Slavia Prague vs Villarreal CF ~  Slavia Praha vs Villarreal

El matching exacto de ``partido`` en SQLite no los detecta. Aqui se normalizan
los dos lados (sufijos FC/CF/FA, ciudades como Masazir, alias Prague/Praha) y
se comparan nombre + hora de inicio (±30 min por defecto).

``teams_match`` se mantiene estricto para liquidaciones; ``same_event`` admite
una similitud alta controlada para deduplicar fuentes.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Optional, Tuple

import config
import timeutil

_TEAM_STOPWORDS = {
    "fc", "cf", "sc", "afc", "cd", "ce", "ca", "cr", "ac", "fk", "fa", "ec",
    "club", "deportivo", "deportiva", "de", "del", "la", "el", "los", "las",
    "w", "women", "woman", "femenino", "femenina", "fem", "pr", "sp", "rj",
    "rs", "u20", "u21", "u23", "reserves", "reserve", "res", "ii", "masazir",
    "istanbul", "prague", "praha",
}

_TEAM_ALIASES = {
    "munchen": "munich",
    "muenchen": "munich",
    "wien": "vienna",
}

DEFAULT_TIME_WINDOW_MINUTES = 30


def plain_text(value: Any) -> str:
    """Minusculas, sin acentos ni caracteres especiales, y espacios simples."""
    text = str(value or "")
    # NFKD descompone ş/ç/ğ (s+cedilla, c+cedilla, g+breve); ı no se descompone.
    text = text.replace("ı", "i").replace("İ", "i")
    text = text.replace("`", "").replace("'", "").replace("’", "")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("ª", "a").replace("º", "o").lower()
    text = re.sub(r"[^a-z0-9.+\-]+", " ", text)
    return " ".join(text.split())


def normalize_team_name(value: Any) -> str:
    """Nombre de equipo normalizado para comparar entre proveedores."""
    tokens = re.findall(r"[a-z0-9]+", plain_text(value))
    normalized = []
    for token in tokens:
        if token in _TEAM_STOPWORDS:
            continue
        normalized.append(_TEAM_ALIASES.get(token, token))
    return " ".join(normalized)


def split_match_name(value: Any) -> Optional[Tuple[str, str]]:
    """``"Local vs Visitante"`` -> (local, visitante), o None si no encaja."""
    text = str(value or "").strip()
    parts = re.split(r"\s+vs\.?\s+", text, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) != 2:
        return None
    home, away = parts[0].strip(), parts[1].strip()
    if not home or not away:
        return None
    return home, away


def fixture_team_names(fixture: dict[str, Any]) -> Tuple[str, str]:
    teams = fixture.get("teams") or {}
    home = ((teams.get("home") or {}).get("name")) or ""
    away = ((teams.get("away") or {}).get("name")) or ""
    return str(home), str(away)


def teams_match(partido: str, fixture: dict[str, Any]) -> bool:
    """True solo si AMBOS equipos coinciden con el orden local/visitante."""
    pair = split_match_name(partido)
    if pair is None:
        return False
    signal_home, signal_away = (normalize_team_name(p) for p in pair)
    fixture_home, fixture_away = (
        normalize_team_name(n) for n in fixture_team_names(fixture)
    )
    if not signal_home or not signal_away or not fixture_home or not fixture_away:
        return False
    return signal_home == fixture_home and signal_away == fixture_away


# Tokens que identifican filiales/equipos distintos; no valen como "extra"
# cuando un nombre es subconjunto de otro (Real Madrid != Real Madrid Castilla,
# Barcelona != Barcelona B).
_NON_EQUIVALENT_EXTRA_TOKENS = {
    "castilla", "reserves", "reserve", "u19", "u20", "u21", "u23", "b", "ii",
}


def team_names_match(a: Any, b: Any) -> bool:
    """Igualdad normalizada, contención de tokens o similitud fuzzy alta."""
    left, right = normalize_team_name(a), normalize_team_name(b)
    if not left or not right:
        return False
    if left == right:
        return True

    left_tokens, right_tokens = set(left.split()), set(right.split())
    # "Real Sociedad" vs "Real Sociedad San Sebastian": el nombre corto esta
    # contenido en el largo. Exigimos >=2 tokens para no casar "Inter" con
    # "Inter Milano"/"Inter Wanica" y rechazamos filiales conocidas.
    if left_tokens <= right_tokens or right_tokens <= left_tokens:
        shorter = left_tokens if left_tokens <= right_tokens else right_tokens
        extra = (right_tokens - left_tokens) if left_tokens <= right_tokens else (
            left_tokens - right_tokens
        )
        if extra & _NON_EQUIVALENT_EXTRA_TOKENS:
            return False
        if len(shorter) >= 2:
            return True

    ratio = SequenceMatcher(None, left, right).ratio()
    overlap = len(left_tokens & right_tokens) / max(len(left_tokens), len(right_tokens))
    return ratio >= 0.75 and overlap >= 0.60


def parse_kickoff_utc(value: Any) -> Optional[datetime]:
    """ISO UTC, ISO con zona o ``YYYY-MM-DD HH:MM VET`` -> datetime UTC."""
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


def same_event(
    partido_a: str,
    partido_b: str,
    inicio_a: Any = "",
    inicio_b: Any = "",
    window_minutes: int = DEFAULT_TIME_WINDOW_MINUTES,
) -> bool:
    """Mismo partido si ambos equipos coinciden y los inicios estan cerca.

    Si falta alguna hora se comparan solo los equipos (compatibilidad con
    registros antiguos); si ambas existen, la diferencia debe ser <= ventana.
    """
    pair_a = split_match_name(partido_a)
    pair_b = split_match_name(partido_b)
    if pair_a is None or pair_b is None:
        return False
    if not (
        team_names_match(pair_a[0], pair_b[0])
        and team_names_match(pair_a[1], pair_b[1])
    ):
        return False
    if not inicio_a or not inicio_b:
        return True
    start_a = parse_kickoff_utc(inicio_a)
    start_b = parse_kickoff_utc(inicio_b)
    if start_a is None or start_b is None:
        return False
    return abs((start_a - start_b).total_seconds()) <= max(0, int(window_minutes)) * 60


def same_match(
    partido_a: str,
    partido_b: str,
    inicio_a: Any = "",
    inicio_b: Any = "",
    window_minutes: int = DEFAULT_TIME_WINDOW_MINUTES,
) -> bool:
    """Alias publico de :func:`same_event` para la deduplicacion de encuentros."""
    return same_event(partido_a, partido_b, inicio_a, inicio_b, window_minutes)


def find_fixture(partido: str, fixtures: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    for fixture in fixtures:
        if teams_match(partido, fixture):
            return fixture
    return None
