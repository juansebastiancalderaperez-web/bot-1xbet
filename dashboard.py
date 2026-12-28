"""
dashboard.py
============
Panel local en Streamlit para gestionar las senales del bot.

    streamlit run dashboard.py

Permite:
- Ver el historial de senales.
- Liquidar cada apuesta PENDIENTE como GANADA / PERDIDA / NULA (calcula la
  ganancia neta automaticamente).
- Ver banca actual, Yield, ROI, acierto y graficas de evolucion.
- Lanzar un escaneo real (`main.py`) o cargar ejemplos (`main.py --demo`) desde
  la barra lateral con `subprocess.run([sys.executable, ...])`.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
import streamlit as st


def _bridge_streamlit_secrets() -> None:
    """Copia st.secrets al entorno antes de importar config/database."""
    try:
        for key in st.secrets:
            name = str(key)
            if name and name.upper() == name and not os.getenv(name):
                os.environ[name] = str(st.secrets[key])
    except Exception:  # fuera de Streamlit o sin secrets.toml
        pass


_bridge_streamlit_secrets()

import config
import timeutil
from api_football_client import ApiFootballBudget
from database import SignalDB
from oddspapi_client import RequestBudget

sys.path.insert(0, str(Path(__file__).resolve().parent))

st.set_page_config(
    page_title="Bot +EV 1xBet | Pinnacle",
    page_icon="chart_with_upwards_trend",
    layout="wide",
    initial_sidebar_state="expanded",
)


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def rerun() -> None:
    """Compatibilidad entre versiones de Streamlit."""
    if hasattr(st, "rerun"):
        st.rerun()
    else:  # pragma: no cover
        st.experimental_rerun()


def _streamlit_version() -> tuple[int, int]:
    try:
        parts = str(getattr(st, "__version__", "0.0")).split(".")
        return int(parts[0]), int(parts[1])
    except (ValueError, IndexError):  # pragma: no cover
        return (0, 0)


# `use_container_width` esta deprecado desde Streamlit 1.49 (se sustituye por
# width="stretch"). Elegimos el argumento correcto segun la version instalada.
_FULL_WIDTH = {"width": "stretch"} if _streamlit_version() >= (1, 49) else {"use_container_width": True}


@st.cache_resource
def get_db() -> SignalDB:
    return SignalDB()


# ---------------------------------------------------------------------------
# Escaneo lanzado desde el panel
# ---------------------------------------------------------------------------
MAIN_SCRIPT = config.BASE_DIR / "main.py"
SCAN_OUTPUT_KEY = "scan_output"      # ultimo resultado en st.session_state
MAX_OUTPUT_CHARS = 8000              # recorte defensivo del texto mostrado


def run_main(*args: str) -> Dict[str, Any]:
    """Ejecuta `main.py` como subproceso con el MISMO interprete del dashboard.

    Devuelve ``{"code": int, "text": str}`` con el comando, el codigo de salida
    y stdout/stderr, listo para mostrar en un `st.expander`. Se lanza con
    ``cwd=BASE_DIR`` para que `config`/`data` apunten al proyecto. El escaneo
    corre aparte del panel: un fallo del bot no tumba Streamlit, y SQLite en
    modo WAL permite que el subproceso escriba mientras el panel lee.
    """
    command = [sys.executable, str(MAIN_SCRIPT), *args]
    header = f"$ {' '.join(command)}"
    try:
        result = subprocess.run(
            command,
            cwd=str(config.BASE_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",   # "Fútbol", "Córners": no depender del locale
            check=False,
        )
    except OSError as exc:  # interprete no encontrado, permisos, ...
        return {"code": -1, "text": f"{header}\nERROR al ejecutar el escaneo: {exc}"}

    parts = [header, f"Codigo de salida: {result.returncode}"]
    if result.stdout.strip():
        parts += ["", result.stdout.rstrip()]
    if result.stderr.strip():
        parts += ["", "-- stderr --", result.stderr.rstrip()]
    return {"code": int(result.returncode), "text": "\n".join(parts)}


def show_scan_output() -> None:
    """Pinta el resultado del ultimo escaneo (sobrevive al `rerun()`)."""
    last = st.session_state.get(SCAN_OUTPUT_KEY) or {}
    text = str(last.get("text") or "")
    if not text:
        return
    if int(last.get("code", 0)) == 0:
        st.success("Escaneo completado.")
    else:
        st.error("El escaneo termino con errores (revisa la salida).")
    with st.expander("Ver salida del escaneo"):
        st.code(text[-MAX_OUTPUT_CHARS:], language="text")
    if st.button("Ocultar salida", key="hide_scan_output", **_FULL_WIDTH):
        st.session_state.pop(SCAN_OUTPUT_KEY, None)
        rerun()


def api_budget_status() -> Optional[Dict[str, Any]]:
    """`RequestBudget().status()` tolerante a fallos (JSON corrupto, permisos)."""
    try:
        return RequestBudget().status()
    except Exception:  # defensivo: el panel nunca debe romperse por esto
        return None


def api_football_budget_status() -> Optional[Dict[str, Any]]:
    """Presupuesto persistente de API-Football, o None si no esta activa."""
    if not (config.APIFOOTBALL_ENABLED and config.APIFOOTBALL_API_KEY):
        return None
    try:
        return ApiFootballBudget().status()
    except Exception:  # JSON corrupto, permisos, ...
        return None


def money(value: Any) -> str:
    try:
        return f"{float(value):,.2f} USD".replace(",", ".")
    except (TypeError, ValueError):
        return "-"


def pct(value: Any, decimals: int = 2) -> str:
    try:
        return f"{float(value):+.{decimals}f}%"
    except (TypeError, ValueError):
        return "-"


def signals_dataframe(rows: List[Dict[str, Any]]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(
            columns=[
                "ID", "Fecha", "Deporte", "Liga", "Partido", "Mercado",
                "Cuota 1xBet", "Cuota Pinnacle", "Prob. real", "+EV %",
                "Stake", "Estado", "Ganancia neta", "Inicio", "IA",
            ]
        )

    df = pd.DataFrame(rows)
    df["Prob. real"] = df["probabilidad"].fillna(0) * 100
    df = df.rename(
        columns={
            "id": "ID",
            "fecha": "Fecha",
            "deporte": "Deporte",
            "liga": "Liga",
            "partido": "Partido",
            "mercado": "Mercado",
            "cuota_1xbet": "Cuota 1xBet",
            "cuota_pinnacle": "Cuota Pinnacle",
            "ev_porcentaje": "+EV %",
            "stake_usd": "Stake",
            "estado": "Estado",
            "ganancia_neta": "Ganancia neta",
            "inicio": "Inicio",
            "alerta_ia": "IA",
        }
    )
    # Fechas en hora local (Argentina, UTC-3). Idempotente: los valores ya
    # formateados ("... ART") se devuelven tal cual.
    if "Fecha" in df.columns:
        df["Fecha"] = df["Fecha"].map(timeutil.format_stamp)
    if "Inicio" in df.columns:
        df["Inicio"] = df["Inicio"].map(timeutil.format_kickoff)
    keep = [
        "ID", "Fecha", "Deporte", "Liga", "Partido", "Mercado", "Cuota 1xBet",
        "Cuota Pinnacle", "Prob. real", "+EV %", "Stake", "Estado",
        "Ganancia neta", "Inicio", "IA",
    ]
    return df[[c for c in keep if c in df.columns]]


def estado_badge(estado: str) -> str:
    return {
        "PENDIENTE": ":orange[PENDIENTE]",
        "GANADA": ":green[GANADA]",
        "PERDIDA": ":red[PERDIDA]",
        "NULA": ":gray[NULA]",
    }.get(str(estado).upper(), str(estado))


# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------
db = get_db()

with st.sidebar:
    st.header("Configuracion")
    bankroll_inicial = st.number_input(
        "Bankroll inicial (USD)",
        min_value=1.0,
        value=float(config.BANKROLL_INICIAL),
        step=10.0,
        help="Cambialo si depositaste o retiraste dinero de la banca.",
    )
    st.divider()
    st.caption(
        f"EV minimo: {config.MIN_EV * 100:.1f}%  \n"
        f"Kelly: {config.KELLY_FRACTION:.2f}  \n"
        f"Stake maximo: {config.MAX_STAKE_PCT * 100:.1f}% del bankroll  \n"
        f"Deportes: {config.active_sports_text()}  \n"
        f"Zona horaria: {timeutil.LABEL} ({timeutil.offset_label()})"
    )
    st.divider()
    if st.button("Recargar datos", **_FULL_WIDTH):
        rerun()

    st.divider()
    # Escaneo como subproceso: usa el mismo Python (.venv) que este dashboard.
    if st.button(
        "Ejecutar escaneo real",
        type="primary",
        help="Lanza main.py: consume peticiones de OddsPapi y puede enviar push.",
        **_FULL_WIDTH,
    ):
        with st.spinner("Escaneando Pinnacle y 1xBet..."):
            st.session_state[SCAN_OUTPUT_KEY] = run_main()
        rerun()

    if st.button(
        "Cargar ejemplos (Demo)",
        help="Lanza main.py --demo --no-notify: no gasta API ni envia push.",
        **_FULL_WIDTH,
    ):
        with st.spinner("Cargando senales de ejemplo..."):
            st.session_state[SCAN_OUTPUT_KEY] = run_main("--demo", "--no-notify")
        rerun()

    if st.button(
        "Auto-liquidar pendientes",
        help="Lanza main.py --settle-only: liquida con API-Football las apuestas vencidas.",
        **_FULL_WIDTH,
    ):
        with st.spinner("Liquidando apuestas pendientes con API-Football..."):
            st.session_state[SCAN_OUTPUT_KEY] = run_main("--settle-only")
        rerun()

    show_scan_output()

    # Consumo de APIs: cada proveedor tiene su propio contador persistente.
    st.caption("Consumo de APIs")
    usage = api_budget_status()
    if usage:
        usado = int(usage["peticiones_hoy"])
        limite = int(usage["limite_diario"])
        color = "red" if usado >= limite else "green"
        st.caption(
            f"OddsPapi: :{color}[{usado}/{limite} hoy] · "
            f"{int(usage['peticiones_mes'])}/{int(usage['limite_mensual'])} mes"
        )
        st.progress(min(1.0, usado / limite) if limite > 0 else 0.0)
    else:
        st.caption("OddsPapi: sin datos (`data/api_usage.json`)")

    af_usage = api_football_budget_status()
    if af_usage:
        af_usado = int(af_usage["peticiones_hoy"])
        af_limite = int(af_usage["limite_diario"])
        af_color = "red" if af_usado >= af_limite else "green"
        st.caption(
            f"API-Football: :{af_color}[{af_usado}/{af_limite} hoy] · "
            f"tope {config.APIFOOTBALL_CALLS_PER_RUN}/corrida"
        )
        st.progress(min(1.0, af_usado / af_limite) if af_limite > 0 else 0.0)
    elif not config.APIFOOTBALL_ENABLED:
        st.caption("API-Football: desactivada")
    else:
        st.caption("API-Football: sin datos o sin clave")

    st.divider()
    st.caption("Base de datos")
    st.code(f"{db.backend}: {db.path}", language=None)

stats = db.stats(bankroll_inicial)
todas = db.list_signals()
pendientes = [r for r in todas if str(r["estado"]).upper() == "PENDIENTE"]

# ---------------------------------------------------------------------------
# Cabecera y metricas
# ---------------------------------------------------------------------------
st.title("Bot de valor (+EV) 1xBet vs Pinnacle")
st.caption(
    "Cuotas de referencia: Pinnacle (sin margen) · Ejecucion: 1xBet · "
    "Alertas push: ntfy.sh · " + timeutil.caption()
)

col1, col2, col3, col4, col5, col6 = st.columns(6)
col1.metric("Banca actual", money(stats["banca_actual"]), pct(stats["roi"]))
col2.metric("Beneficio neto", money(stats["neto"]))
col3.metric("Yield", f"{stats['yield']:+.2f}%")
col4.metric("ROI", f"{stats['roi']:+.2f}%")
col5.metric("Acierto", f"{stats['acierto']:.1f}%")
col6.metric("Pendientes", f"{stats['pendientes']:.0f}", money(stats["stake_pendiente"]))

if stats["total_senales"] == 0:
    st.info(
        "Todavia no hay senales en la base de datos. Ejecuta `python3 main.py --demo` "
        "para generar ejemplos o `python3 main.py` para un escaneo real."
    )

tab_pend, tab_hist, tab_metrics = st.tabs(
    [f"Pendientes ({len(pendientes)})", f"Historial ({len(todas)})", "Metricas y graficas"]
)

# ---------------------------------------------------------------------------
# Tab 1: pendientes con botones de liquidacion
# ---------------------------------------------------------------------------
with tab_pend:
    if not pendientes:
        st.success("No hay apuestas pendientes de liquidar.")
    else:
        st.write("Marca el resultado real de cada apuesta. La ganancia se calcula sola.")
        for row in pendientes:
            with st.container(border=True):
                left, mid, right = st.columns([3, 3, 2])

                with left:
                    st.markdown(f"**{row['partido']}**")
                    st.caption(
                        f"{row['deporte']} · {row['liga'] or 'sin competicion'} · "
                        f"{row['mercado']}"
                    )
                    st.caption(
                        f"Senal: {row['fecha']}"
                        + (
                            f" · Inicio: {timeutil.format_kickoff(row['inicio'])}"
                            if row["inicio"]
                            else ""
                        )
                    )

                with mid:
                    st.markdown(
                        f"1xBet **{row['cuota_1xbet']:.2f}** · Pinnacle "
                        f"{row['cuota_pinnacle']:.2f} · +EV **{row['ev_porcentaje']:+.2f}%**"
                    )
                    st.caption(
                        f"Prob. real {float(row['probabilidad']) * 100:.1f}% · "
                        f"Stake {money(row['stake_usd'])}"
                    )
                    if row["alerta_ia"]:
                        st.info(row["alerta_ia"])

                with right:
                    b1, b2, b3 = st.columns(3)
                    if b1.button("GANADA", key=f"win_{row['id']}", type="primary"):
                        db.set_estado(row["id"], "GANADA")
                        st.toast(f"Ganada: +{money(float(row['stake_usd']) * (float(row['cuota_1xbet']) - 1))}")
                        rerun()
                    if b2.button("PERDIDA", key=f"lose_{row['id']}"):
                        db.set_estado(row["id"], "PERDIDA")
                        st.toast(f"Perdida: -{money(row['stake_usd'])}")
                        rerun()
                    if b3.button("NULA", key=f"void_{row['id']}"):
                        db.set_estado(row["id"], "NULA")
                        st.toast("Nula: stake devuelto")
                        rerun()

# ---------------------------------------------------------------------------
# Tab 2: historial
# ---------------------------------------------------------------------------
with tab_hist:
    if not todas:
        st.info("El historial esta vacio.")
    else:
        filtro = st.multiselect(
            "Filtrar por estado",
            options=["PENDIENTE", "GANADA", "PERDIDA", "NULA"],
            default=["PENDIENTE", "GANADA", "PERDIDA", "NULA"],
        )
        rows = [r for r in todas if str(r["estado"]).upper() in filtro]
        df = signals_dataframe(rows)

        st.dataframe(
            df,
            hide_index=True,
            **_FULL_WIDTH,
            column_config={
                "Cuota 1xBet": st.column_config.NumberColumn(format="%.2f"),
                "Cuota Pinnacle": st.column_config.NumberColumn(format="%.2f"),
                "Prob. real": st.column_config.NumberColumn(format="%.1f%%"),
                "+EV %": st.column_config.NumberColumn(format="%+.2f%%"),
                "Stake": st.column_config.NumberColumn(format="%.0f"),
                "Ganancia neta": st.column_config.NumberColumn(format="%+.2f"),
            },
        )

        csv = df.to_csv(index=False).encode("utf-8")
        st.download_button(
            "Descargar CSV",
            data=csv,
            file_name="senales_bot_1xbet.csv",
            mime="text/csv",
        )

        with st.expander("Corregir un resultado o borrar una senal"):
            ids = [r["id"] for r in todas]
            selected = st.selectbox("ID de la senal", ids)
            nuevo = st.selectbox("Nuevo estado", ["PENDIENTE", "GANADA", "PERDIDA", "NULA"])
            c1, c2 = st.columns(2)
            if c1.button("Aplicar cambio"):
                db.set_estado(int(selected), nuevo)
                rerun()
            if c2.button("Borrar senal"):
                db.delete_signal(int(selected))
                rerun()

# ---------------------------------------------------------------------------
# Tab 3: metricas y graficas
# ---------------------------------------------------------------------------
with tab_metrics:
    resueltas = [r for r in todas if str(r["estado"]).upper() != "PENDIENTE"]

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Turnover", money(stats["turnover"]))
    m2.metric("Stake medio", money(stats["stake_medio"]))
    m3.metric("EV medio", f"{stats['ev_medio']:+.2f}%")
    m4.metric("Nulas", f"{stats['nulas']:.0f}")

    if resueltas:
        curva = pd.DataFrame(db.equity_curve(bankroll_inicial))
        st.subheader("Evolucion de la banca")
        st.line_chart(curva.set_index("n")["banca"], height=280)

        st.subheader("Beneficio por apuesta resuelta")
        st.bar_chart(curva.iloc[1:].set_index("n")["ganancia"], height=220)

    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Resultado por deporte")
        por_deporte = db.by_sport()
        if por_deporte:
            df_sport = pd.DataFrame(por_deporte).rename(
                columns={"deporte": "Deporte", "n": "Senales", "neto": "Neto", "turnover": "Turnover"}
            )
            st.dataframe(df_sport, hide_index=True, **_FULL_WIDTH)
        else:
            st.caption("Sin datos.")

    with c2:
        st.subheader("Reparto por estado")
        if todas:
            reparto = (
                pd.DataFrame(todas)["estado"]
                .str.upper()
                .value_counts()
                .rename_axis("Estado")
                .reset_index(name="Cantidad")
            )
            st.dataframe(reparto, hide_index=True, **_FULL_WIDTH)
        else:
            st.caption("Sin datos.")

    if resueltas:
        st.subheader("Detalle liquidado")
        df_res = signals_dataframe(resueltas)
        cols = ["Fecha", "Partido", "Mercado", "Cuota 1xBet", "Stake", "Estado", "Ganancia neta"]
        st.dataframe(df_res[cols], hide_index=True, **_FULL_WIDTH)

st.divider()
st.caption(
    "Aviso: este panel es una herramienta de analisis. Las apuestas con valor "
    "esperado positivo siguen teniendo varianza y pueden perder. Apuesta solo "
    "lo que puedas permitirte perder."
)
