"""Test unitario de deduplicacion entre OddsPapi y API-Football.

Ejecutar:  .venv/bin/python test_duplicate_dedup.py
"""

import os
import tempfile
from typing import Any, Dict

import main
from database import SignalDB
from oddspapi_client import EventOdds
from team_names import normalize_team_name, same_event, same_match


class _DummyAI:
    def write_alert(self, *_args, **_kwargs):
        raise AssertionError("no debe llamarse a la IA en este test")


class _DummyNotifier:
    def send_signal(self, *_args, **_kwargs):
        raise AssertionError("no debe enviarse push en este test")


def _cards_event(home: str, away: str, line: str, start_utc: str) -> EventOdds:
    return EventOdds(
        sport="Fútbol",
        league="International",
        home=home,
        away=away,
        start_time=start_utc,
        start_time_utc=start_utc,
        event_id=f"{home}-{line}",
        odds={
            f"total_cards:{line}": {
                "OVER": {"pinnacle": 1.90, "1xbet": 2.10},
                "UNDER": {"pinnacle": 1.90, "1xbet": 1.75},
            }
        },
    )


def _corners_event(home: str, away: str, line: str, start_utc: str) -> EventOdds:
    return EventOdds(
        sport="Fútbol",
        league="International",
        home=home,
        away=away,
        start_time=start_utc,
        start_time_utc=start_utc,
        event_id=f"{home}-corners-{line}",
        odds={
            f"total_corners:{line}": {
                "OVER": {"pinnacle": 1.90, "1xbet": 2.10},
                "UNDER": {"pinnacle": 1.90, "1xbet": 1.75},
            }
        },
    )


def _run() -> None:
    # 1) Normalizacion y comparacion de alias.
    assert normalize_team_name("Sabah Masazir") == "sabah"
    assert normalize_team_name("Sabah FA") == "sabah"
    assert normalize_team_name("Slavia Prague") == normalize_team_name(
        "Slavia Praha"
    )
    assert normalize_team_name("Besiktas Istanbul") == "besiktas"
    assert normalize_team_name("Beşiktaş") == "besiktas"
    assert normalize_team_name("Hapoel Be`er Sheva FC") == normalize_team_name(
        "Hapoel Beer Sheva"
    )
    assert same_match(
        "Besiktas Istanbul vs Hapoel Be`er Sheva FC",
        "Beşiktaş vs Hapoel Beer Sheva",
        "2026-11-26 13:30:20",
        "2026-11-26 13:33:42",
    )
    assert same_match(
        "Sabah Masazir vs FC Barcelona",
        "Sabah FA vs Barcelona",
        "2026-11-25 13:30 VET",
        "2026-11-25 13:33 VET",
    )
    assert same_match(
        "Slavia Prague vs Villarreal CF",
        "Slavia Praha vs Villarreal",
        "2026-11-25 13:30 VET",
        "2026-11-25 13:33 VET",
    )
    assert same_match(
        "Real Sociedad San Sebastian vs Real Madrid",
        "Real Sociedad vs Real Madrid",
        "2026-12-02 13:30:18",
        "2026-12-02 13:33:38",
    )
    # No debe confundir el primer equipo con su filial.
    assert not same_match(
        "Real Madrid vs Real Sociedad",
        "Real Madrid Castilla vs Real Sociedad",
        "2026-12-02 13:30:00",
        "2026-12-02 13:33:00",
    )
    assert not same_event(
        "Sabah Masazir vs FC Barcelona",
        "Sabah FA vs Barcelona",
        "2026-11-25 13:30 VET",
        "2026-11-25 14:10 VET",
    )

    handle, tmp_path = tempfile.mkstemp(suffix=".db")
    os.close(handle)
    os.unlink(tmp_path)
    try:
        db = SignalDB(tmp_path)
        first = _cards_event(
            "Sabah Masazir",
            "FC Barcelona",
            "3",
            "2026-11-25 13:30 VET",
        )
        second = _cards_event(
            "Sabah FA",
            "Barcelona",
            "3.5",
            "2026-11-25 13:33 VET",
        )

        # 2) Misma corrida sin persistencia (--dry-run): `seen` en memoria.
        seen: list[Dict[str, Any]] = []
        counters_first = main.analyze_events(
            "futbol",
            [first],
            db=db,
            ai_writer=_DummyAI(),
            notifier=_DummyNotifier(),
            bankroll=500,
            dry_run=True,
            use_ai=False,
            use_notify=False,
            enforce_pregame=False,
            seen=seen,
        )
        counters_second = main.analyze_events(
            "futbol",
            [second],
            db=db,
            ai_writer=_DummyAI(),
            notifier=_DummyNotifier(),
            bankroll=500,
            dry_run=True,
            use_ai=False,
            use_notify=False,
            enforce_pregame=False,
            seen=seen,
        )
        assert counters_first["nuevas"] == 1, counters_first
        assert counters_second["nuevas"] == 0, counters_second
        assert counters_second["duplicadas"] == 1, counters_second
        assert len(seen) == 1, seen

        # 3) Entre corridas: la segunda fuente debe ver la fila persistida.
        db2 = SignalDB(tmp_path)
        first_saved = main.analyze_events(
            "futbol",
            [first],
            db=db2,
            ai_writer=_DummyAI(),
            notifier=_DummyNotifier(),
            bankroll=500,
            dry_run=False,
            use_ai=False,
            use_notify=False,
            enforce_pregame=False,
            seen=[],
        )
        second_saved = main.analyze_events(
            "futbol",
            [second],
            db=db2,
            ai_writer=_DummyAI(),
            notifier=_DummyNotifier(),
            bankroll=500,
            dry_run=False,
            use_ai=False,
            use_notify=False,
            enforce_pregame=False,
            seen=[],
        )
        assert first_saved["nuevas"] == 1, first_saved
        assert second_saved["nuevas"] == 0, second_saved
        assert len(db2.list_signals()) == 1, db2.list_signals()
        assert db2.exists_group(
            "Sabah FA vs Barcelona",
            "tarjetas",
            "2026-11-25 13:33 VET",
        )

        # 4) Regla de UNA sola apuesta total por encuentro, aunque el segundo
        # mercado sea de otro grupo (tarjetas vs corners).
        besiktas_cards = _cards_event(
            "Besiktas Istanbul",
            "Hapoel Be`er Sheva FC",
            "4.5",
            "2026-11-26 13:30:20",
        )
        besiktas_corners = _corners_event(
            "Beşiktaş",
            "Hapoel Beer Sheva",
            "10",
            "2026-11-26 13:33:42",
        )
        first_besiktas = main.analyze_events(
            "futbol",
            [besiktas_cards],
            db=db2,
            ai_writer=_DummyAI(),
            notifier=_DummyNotifier(),
            bankroll=500,
            dry_run=False,
            use_ai=False,
            use_notify=False,
            enforce_pregame=False,
            seen=[],
        )
        second_besiktas = main.analyze_events(
            "futbol",
            [besiktas_corners],
            db=db2,
            ai_writer=_DummyAI(),
            notifier=_DummyNotifier(),
            bankroll=500,
            dry_run=False,
            use_ai=False,
            use_notify=False,
            enforce_pregame=False,
            seen=[],
        )
        assert first_besiktas["nuevas"] == 1, first_besiktas
        assert second_besiktas["nuevas"] == 0, second_besiktas
        assert db2.exists_match(
            "Beşiktaş vs Hapoel Beer Sheva",
            "2026-11-26 13:33:42",
        )
        assert len(db2.list_signals()) == 2, db2.list_signals()  # Sabah + Besiktas

        # 5) Real Sociedad San Sebastian vs Real Sociedad: mismo encuentro.
        sociedad_cards = _cards_event(
            "Real Sociedad San Sebastian",
            "Real Madrid",
            "5",
            "2026-12-02 13:30:18",
        )
        sociedad_corners = _corners_event(
            "Real Sociedad",
            "Real Madrid",
            "10",
            "2026-12-02 13:33:38",
        )
        first_sociedad = main.analyze_events(
            "futbol",
            [sociedad_cards],
            db=db2,
            ai_writer=_DummyAI(),
            notifier=_DummyNotifier(),
            bankroll=500,
            dry_run=False,
            use_ai=False,
            use_notify=False,
            enforce_pregame=False,
            seen=[],
        )
        second_sociedad = main.analyze_events(
            "futbol",
            [sociedad_corners],
            db=db2,
            ai_writer=_DummyAI(),
            notifier=_DummyNotifier(),
            bankroll=500,
            dry_run=False,
            use_ai=False,
            use_notify=False,
            enforce_pregame=False,
            seen=[],
        )
        assert first_sociedad["nuevas"] == 1, first_sociedad
        assert second_sociedad["nuevas"] == 0, second_sociedad
        assert db2.exists_match(
            "Real Sociedad vs Real Madrid",
            "2026-12-02 13:33:38",
        )
        assert len(db2.list_signals()) == 3, db2.list_signals()  # + Real Sociedad
        db2.close()
        db.close()
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(tmp_path + suffix)
            except OSError:
                pass

    print("test_duplicate_dedup: OK")
    print("  Sabah Masazir vs FC Barcelona == Sabah FA vs Barcelona")
    print("  Besiktas Istanbul vs Hapoel Be`er Sheva FC == Beşiktaş vs Hapoel Beer Sheva")
    print("  Slavia Prague == Slavia Praha")
    print("  Real Sociedad San Sebastian == Real Sociedad")
    print("  Una sola apuesta total por encuentro, aunque cambie el grupo")


if __name__ == "__main__":  # pragma: no cover
    _run()
