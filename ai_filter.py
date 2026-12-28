"""
ai_filter.py
============
Redaccion de la alerta con IA (OpenRouter).

Solo se llama para apuestas que ya superaron el filtro matematico (+EV >= 3%),
asi que el coste es minimo: una peticion por senal.

Modelo principal : openai/gpt-6-luna
Fallback         : deepseek/deepseek-v4.1-flash

Si no hay clave, falla la red, el modelo no existe o la respuesta es basura,
SIEMPRE se devuelve un texto de respaldo generado con plantilla: el pipeline
nunca se queda sin mensaje para la notificacion.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Mapping, Optional

import requests

import config

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "Eres un analista cuantitativo senior de apuestas deportivas de valor (+EV). "
    "Escribes en espanol neutro, con tono profesional y directo. "
    "No prometes ganancias, no usas emojis, no usas markdown. "
    "No inventas datos: usa solo las cifras que se te dan."
)

USER_PROMPT_TEMPLATE = """Analiza esta senal y redacta la alerta para el usuario.

Partido: {partido}
Competicion: {liga}
Deporte: {deporte}
Mercado: {mercado}
Cuota 1xBet (donde se apuesta): {cuota_1xbet:.2f}
Cuota Pinnacle (referencia): {cuota_pinnacle:.2f}
Probabilidad real de Pinnacle sin margen: {probabilidad:.1f}%
Cuota justa segun esa probabilidad: {cuota_justa:.2f}
Valor esperado (+EV): {ev:.1f}%
Stake sugerido (Kelly fraccionado): {stake:.0f} USD

Escribe un mensaje de 3 o 4 frases (maximo 70 palabras) que incluya:
1. Por que existe ventaja matematica, comparando la probabilidad sin margen de
   Pinnacle con la cuota que paga 1xBet.
2. El +EV y el stake sugerido.
3. Un recordatorio de verificar alineaciones y lesiones antes de apostar.

Devuelve SOLO el texto del mensaje, sin titulos ni comillas."""


def _fmt_number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class AIAlertWriter:
    """Genera el texto de la alerta con OpenRouter y fallback por plantilla."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        models: Optional[List[str]] = None,
        timeout: int = 30,
        enabled: Optional[bool] = None,
        session: Optional[requests.Session] = None,
        url: Optional[str] = None,
    ) -> None:
        self.api_key = (api_key if api_key is not None else config.OPENROUTER_API_KEY) or ""
        self.enabled = config.AI_FILTER_ENABLED if enabled is None else bool(enabled)
        self.url = url or config.OPENROUTER_URL
        self.timeout = timeout

        candidates = models if models is not None else [
            config.OPENROUTER_MODEL,
            config.OPENROUTER_FALLBACK_MODEL,
        ]
        # sin duplicados y sin vacios, respetando el orden
        self.models: List[str] = []
        for model in candidates:
            if model and model not in self.models:
                self.models.append(model)

        self.session = session or requests.Session()
        self.last_model_used: Optional[str] = None

    # -- helpers ------------------------------------------------------------
    @property
    def available(self) -> bool:
        return self.enabled and bool(self.api_key) and bool(self.models)

    @staticmethod
    def build_prompt(signal: Mapping[str, Any]) -> str:
        probability = _fmt_number(signal.get("probabilidad"))
        cuota_justa = _fmt_number(signal.get("cuota_justa"))
        if cuota_justa <= 1.0 and probability > 0:
            cuota_justa = 1.0 / probability
        return USER_PROMPT_TEMPLATE.format(
            partido=signal.get("partido", "?"),
            liga=signal.get("liga", "") or "No indicada",
            deporte=signal.get("deporte", "?"),
            mercado=signal.get("mercado", "?"),
            cuota_1xbet=_fmt_number(signal.get("cuota_1xbet")),
            cuota_pinnacle=_fmt_number(signal.get("cuota_pinnacle")),
            probabilidad=probability * 100.0,
            cuota_justa=cuota_justa,
            ev=_fmt_number(signal.get("ev_porcentaje")),
            stake=_fmt_number(signal.get("stake_usd")),
        )

    @staticmethod
    def fallback_text(signal: Mapping[str, Any]) -> str:
        """Texto determinista por si la IA no esta disponible."""
        probability = _fmt_number(signal.get("probabilidad"))
        ev = _fmt_number(signal.get("ev_porcentaje"))
        cuota_1xbet = _fmt_number(signal.get("cuota_1xbet"))
        cuota_pinnacle = _fmt_number(signal.get("cuota_pinnacle"))
        stake = _fmt_number(signal.get("stake_usd"))
        return (
            f"Pinnacle (sin margen) otorga un {probability * 100:.1f}% a este resultado, "
            f"pero 1xBet lo paga a {cuota_1xbet:.2f} frente a la cuota de referencia "
            f"{cuota_pinnacle:.2f}: un +EV del {ev:.1f}%. "
            f"Stake sugerido de {stake:.0f} USD con Kelly fraccionado. "
            "Verifica alineaciones y lesiones antes de apostar."
        )

    @staticmethod
    def _clean(text: str) -> str:
        text = text.strip()
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
        text = text.strip("\"'“”«» \n\t")
        text = re.sub(r"[*_#]+", "", text)
        text = re.sub(r"\s+", " ", text)
        return text[:700].strip()

    # -- OpenRouter ---------------------------------------------------------
    def _call_model(self, model: str, prompt: str) -> Optional[str]:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.6,
            "max_tokens": 260,
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "http://localhost:8501",
            "X-Title": "Bot +EV 1xBet",
        }

        try:
            response = self.session.post(
                self.url, json=payload, headers=headers, timeout=(6, self.timeout)
            )
        except requests.Timeout:
            logger.warning("OpenRouter timeout con %s", model)
            return None
        except requests.RequestException as exc:
            logger.warning("OpenRouter error de red con %s: %s", model, exc)
            return None

        if response.status_code == 404:
            logger.warning("Modelo no disponible en OpenRouter: %s (404)", model)
            return None
        if response.status_code == 401:
            logger.warning("OpenRouter rechazo la API key (401); se usara el texto de respaldo.")
            return None
        if response.status_code == 429:
            logger.warning("OpenRouter rate limit (429) con %s", model)
            return None
        if response.status_code != 200:
            logger.warning("OpenRouter HTTP %s con %s: %s", response.status_code, model, response.text[:160])
            return None

        try:
            data = response.json()
        except ValueError:
            logger.warning("OpenRouter devolvio una respuesta no JSON con %s", model)
            return None

        if isinstance(data, dict) and data.get("error"):
            logger.warning("OpenRouter error con %s: %s", model, str(data["error"])[:160])
            return None

        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            logger.warning("Respuesta inesperada de OpenRouter con %s", model)
            return None

        if not isinstance(content, str) or not content.strip():
            return None

        cleaned = self._clean(content)
        if len(cleaned) < 40:  # respuesta demasiado corta: no es util
            return None
        return cleaned

    # -- API publica --------------------------------------------------------
    def write_alert(self, signal: Mapping[str, Any]) -> str:
        """Devuelve el texto de la alerta (IA o respaldo). Nunca lanza excepcion."""
        fallback = self.fallback_text(signal)

        if not self.available:
            logger.info("IA desactivada o sin clave: se usa el texto de respaldo.")
            return fallback

        prompt = self.build_prompt(signal)
        for model in self.models:
            text = self._call_model(model, prompt)
            if text:
                self.last_model_used = model
                logger.info("Alerta redactada por %s", model)
                return text

        logger.warning("Ningun modelo respondio; se usa el texto de respaldo.")
        self.last_model_used = None
        return fallback


# Alias corto por comodidad
def write_alert(signal: Mapping[str, Any], writer: Optional[AIAlertWriter] = None) -> str:
    return (writer or AIAlertWriter()).write_alert(signal)


# ---------------------------------------------------------------------------
# Demo:  python3 ai_filter.py --demo
# ---------------------------------------------------------------------------
_DEMO_SIGNAL: Dict[str, Any] = {
    "partido": "Arsenal vs Chelsea",
    "liga": "Premier League",
    "deporte": "Fútbol",
    "mercado": "Ganador del partido - Local",
    "cuota_pinnacle": 2.00,
    "cuota_1xbet": 2.25,
    "probabilidad": 0.4884,
    "cuota_justa": 2.0476,
    "ev_porcentaje": 9.88,
    "stake_usd": 10,
}


if __name__ == "__main__":  # pragma: no cover
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    writer = AIAlertWriter()
    print(f"Modelos configurados : {writer.models}")
    print(f"IA disponible        : {writer.available}")
    print("-" * 70)
    print(writer.write_alert(_DEMO_SIGNAL))
    print("-" * 70)
    print(f"Modelo usado         : {writer.last_model_used or 'plantilla de respaldo'}")
