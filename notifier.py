"""
notifier.py
===========
Envio de notificaciones push al iPhone mediante ntfy.sh.

Uso normal (desde main.py):
    notifier = NtfyNotifier()
    notifier.send_signal(signal, ai_text)

Prueba manual:
    python3 notifier.py --test
    python3 notifier.py --test --topic  mi-topic-personal

Detalles:
- POST a https://ntfy.sh/{NTFY_TOPIC}
- Cabecera "Priority: high" (ntfy la trata como prioridad 4)
- El titulo se envia saneado a ASCII (las cabeceras HTTP no son UTF-8
  fiablemente); el cuerpo si lleva acentos porque ntfy lo interpreta como UTF-8.
- Reintento simple y mensajes truncados al limite de ntfy (4096 bytes).
- Las horas se muestran en la zona del bot (America/Argentina/Buenos_Aires,
  UTC-3): el startTime UTC de OddsPapi se convierte a "YYYY-MM-DD HH:MM ART".
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import time
import unicodedata
from typing import Any, Dict, Mapping, Optional

import requests

import config
import timeutil

logger = logging.getLogger(__name__)

MAX_BODY_CHARS = 3800
TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def to_ascii(text: str) -> str:
    """Quita acentos y caracteres no ASCII (para cabeceras HTTP)."""
    normalized = unicodedata.normalize("NFKD", str(text))
    return normalized.encode("ascii", "ignore").decode("ascii")


def _money(value: Any) -> str:
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "?"


def _num(value: Any, decimals: int = 1) -> str:
    try:
        return f"{float(value):.{decimals}f}"
    except (TypeError, ValueError):
        return "?"


def format_signal_message(signal: Mapping[str, Any], ai_text: str = "") -> str:
    """Cuerpo de la notificacion con todos los detalles de la apuesta."""
    lines = [
        "Nueva apuesta de valor detectada",
        "",
        f"Partido: {signal.get('partido', '?')}",
        f"Deporte: {signal.get('deporte', '?')}",
    ]
    if signal.get("liga"):
        lines.append(f"Competicion: {signal['liga']}")
    if signal.get("inicio"):
        # startTime UTC de OddsPapi -> hora local legible (ART, UTC-3).
        lines.append(f"Inicio: {timeutil.format_kickoff(signal['inicio'])}")

    lines += [
        f"Mercado: {signal.get('mercado', '?')}",
        "",
        f"Cuota 1xBet: {_money(signal.get('cuota_1xbet'))}",
        f"Cuota Pinnacle: {_money(signal.get('cuota_pinnacle'))}",
        f"Prob. real (sin margen): {_num(float(signal.get('probabilidad') or 0) * 100)}%",
        f"Valor esperado: +{_num(signal.get('ev_porcentaje'))}%",
        f"Monto sugerido: {_num(signal.get('stake_usd'), 0)} USD",
    ]

    if ai_text:
        lines += ["", f"IA: {ai_text}"]

    lines += ["", "Verifica alineaciones y lesiones antes de apostar."]
    message = "\n".join(lines)

    if len(message) > MAX_BODY_CHARS:
        message = message[: MAX_BODY_CHARS - 3].rstrip() + "..."
    return message


def format_signal_title(signal: Mapping[str, Any]) -> str:
    ev = _num(signal.get("ev_porcentaje"))
    return f"ALERTA +EV {ev}% | {signal.get('partido', 'Apuesta de valor')}"


class NtfyNotifier:
    """Cliente minimo de ntfy.sh."""

    def __init__(
        self,
        topic: Optional[str] = None,
        server: Optional[str] = None,
        token: Optional[str] = None,
        timeout: int = 12,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.topic = (topic if topic is not None else config.NTFY_TOPIC).strip()
        self.server = (server or config.NTFY_SERVER).rstrip("/")
        self.token = token if token is not None else config.NTFY_TOKEN
        self.timeout = timeout
        self.session = session or requests.Session()
        self.last_response: Optional[Dict[str, Any]] = None

    # -- validacion ---------------------------------------------------------
    @property
    def configured(self) -> bool:
        return bool(self.topic) and bool(TOPIC_RE.match(self.topic)) and "cambia-este-topic" not in self.topic

    @property
    def url(self) -> str:
        return f"{self.server}/{self.topic}"

    def _headers(self, title: str, priority: str, tags: Optional[str]) -> Dict[str, str]:
        headers = {
            "Title": to_ascii(title)[:120] or "Bot +EV",
            "Priority": priority,
            "Content-Type": "text/plain; charset=utf-8",
        }
        if tags:
            headers["Tags"] = tags
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    # -- envio --------------------------------------------------------------
    def send(
        self,
        title: str,
        message: str,
        priority: str = "high",
        tags: Optional[str] = None,
        retries: int = 1,
    ) -> bool:
        """Envia una notificacion. Devuelve True si ntfy respondio 2xx."""
        if not self.topic:
            logger.error("NTFY_TOPIC vacio: no se puede notificar.")
            return False
        if not TOPIC_RE.match(self.topic):
            logger.error(
                "NTFY_TOPIC invalido (%r): solo letras, numeros, '-' y '_' (max 64).", self.topic
            )
            return False
        if "cambia-este-topic" in self.topic:
            logger.error(
                "NTFY_TOPIC sigue siendo el de ejemplo. Pon un topic propio y secreto en .env."
            )
            return False

        body = message.encode("utf-8")
        headers = self._headers(title, priority, tags)

        for attempt in range(retries + 1):
            try:
                response = self.session.post(
                    self.url, data=body, headers=headers, timeout=self.timeout
                )
            except requests.Timeout:
                logger.warning("Timeout enviando notificacion a ntfy (intento %d)", attempt + 1)
            except requests.RequestException as exc:
                logger.warning("Error de red enviando a ntfy (intento %d): %s", attempt + 1, exc)
            else:
                try:
                    payload = response.json()
                except ValueError:
                    payload = {"raw": response.text[:200]}

                self.last_response = payload if isinstance(payload, dict) else {"raw": payload}

                if 200 <= response.status_code < 300:
                    logger.info("Notificacion enviada a ntfy: %s", title)
                    return True

                logger.error(
                    "ntfy respondio HTTP %s: %s", response.status_code, str(self.last_response)[:200]
                )
                if response.status_code == 401:
                    logger.error("Revisa NTFY_TOKEN: el topic es privado o el token no es valido.")
                    return False
                if response.status_code == 429:
                    time.sleep(3)

            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))

        return False

    def send_signal(self, signal: Mapping[str, Any], ai_text: str = "") -> bool:
        return self.send(
            title=format_signal_title(signal),
            message=format_signal_message(signal, ai_text),
            priority="high",
        )

    def send_test(self) -> bool:
        message = (
            "Si ves esta notificacion en tu iPhone, el bot de valor +EV esta "
            "correctamente conectado a ntfy.\n\n"
            f"Servidor: {self.server}\n"
            f"Topic: {self.topic}\n"
            f"Bankroll inicial: {_money(config.BANKROLL_INICIAL)} USD\n"
            f"EV minimo: {config.MIN_EV * 100:.1f}%\n"
            f"Stake maximo: {config.MAX_STAKE_PCT * 100:.1f}% del bankroll\n"
            f"Zona horaria: {timeutil.TZ_NAME} ({timeutil.LABEL}, {timeutil.offset_label()})"
        )
        return self.send(title="Prueba - Bot +EV 1xBet", message=message, priority="high")


# ---------------------------------------------------------------------------
# CLI:  python3 notifier.py --test
# ---------------------------------------------------------------------------
def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Notificador push ntfy.sh del bot +EV")
    parser.add_argument("--test", action="store_true", help="Envia una notificacion de prueba")
    parser.add_argument("--topic", default=None, help="Topic de ntfy (por defecto NTFY_TOPIC)")
    parser.add_argument("--server", default=None, help="Servidor ntfy (por defecto https://ntfy.sh)")
    parser.add_argument("--title", default=None, help="Titulo personalizado (solo con --test)")
    parser.add_argument("--message", default=None, help="Mensaje personalizado (solo con --test)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    notifier = NtfyNotifier(topic=args.topic, server=args.server)
    if not notifier.topic:
        print("[X] NTFY_TOPIC vacio. Configura el archivo .env antes de probar.", file=sys.stderr)
        return 2
    if not TOPIC_RE.match(notifier.topic):
        print(f"[X] Topic invalido: {notifier.topic!r}", file=sys.stderr)
        return 2
    if "cambia-este-topic" in notifier.topic:
        print(
            "[X] El topic sigue siendo el de ejemplo. Edita .env y pon un topic propio "
            "(solo letras, numeros, '-' y '_').",
            file=sys.stderr,
        )
        return 2

    if args.title or args.message:
        ok = notifier.send(
            title=args.title or "Prueba - Bot +EV 1xBet",
            message=args.message or "Notificacion de prueba del bot +EV.",
        )
    else:
        ok = notifier.send_test()

    print(f"Topic : {notifier.topic}")
    print(f"URL   : {notifier.url}")
    print(f"Estado: {'OK - notificacion enviada' if ok else 'ERROR - revisa el topic o la conexion'}")
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
