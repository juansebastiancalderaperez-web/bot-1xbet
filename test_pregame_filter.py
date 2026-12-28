"""Test unitario del filtro estricto pre-partido (sin red ni base real).

Ejecutar:  .venv/bin/python test_pregame_filter.py
"""

from datetime import datetime, timezone

import main
import timeutil
from oddspapi_client import EventOdds


class _DummyDB:
    def exists(self, *_args, **_kwargs):
        raise AssertionError("no debe consultar la DB un evento ya empezado")

    def exists_group(self, *_args, **_kwargs):
        raise AssertionError("no debe consultar grupos un evento ya empezado")

    def add_signal(self, *_args, **_kwargs):
        raise AssertionError("no debe guardar un evento ya empezado")


class _DummyAI:
    def write_alert(self, *_args, **_kwargs):
        raise AssertionError("no debe llamar a la IA un evento ya empezado")


class _DummyNotifier:
    def send_signal(self, *_args, **_kwargs):
        raise AssertionError("no debe notificar un evento ya empezado")


def _event(start_utc: str, event_id: str) -> EventOdds:
    return EventOdds(
        sport="Fútbol",
        league="Test",
        home="Alpha",
        away="Beta",
        start_time=timeutil.format_kickoff(start_utc),
        start_time_utc=start_utc,
        event_id=event_id,
        odds={
            "h2h": {
                "HOME": {"pinnacle": 2.00, "1xbet": 2.30},
                "DRAW": {"pinnacle": 3.50, "1xbet": 3.40},
                "AWAY": {"pinnacle": 4.20, "1xbet": 4.00},
            }
        },
    )


def _run() -> None:
    now = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)

    # 5 minutos exactos ya no valen; 5:01 si.
    assert main.pregame_rejection_reason(
        _event("2026-11-22T12:05:00Z", "limit"), now=now
    )
    assert not main.pregame_rejection_reason(
        _event("2026-11-22T12:05:01Z", "future"), now=now
    )
    # 00:00 UTC es una fecha sin hora real: se descarta sin confirmacion NS.
    assert "00:00" in main.pregame_rejection_reason(
        _event("2026-11-22T00:00:00Z", "midnight"), now=now
    )

    past = _event("2026-11-22T11:59:59Z", "past")
    counters = main.analyze_events(
        "futbol",
        [past],
        db=_DummyDB(),
        ai_writer=_DummyAI(),
        notifier=_DummyNotifier(),
        bankroll=500,
        dry_run=True,
        use_ai=False,
        use_notify=False,
        enforce_pregame=True,
        now=now,
    )
    assert counters["descartados_tiempo"] == 1, counters
    assert counters["mercados"] == 0, counters
    assert counters["oportunidades"] == 0, counters
    assert counters["nuevas"] == 0, counters

    print("test_pregame_filter: OK")
    print("  Evento en el pasado rechazado antes de calcular +EV")
    print("  Evento a ahora+5min rechazado; a ahora+5min+1s aceptado")


if __name__ == "__main__":  # pragma: no cover
    _run()
