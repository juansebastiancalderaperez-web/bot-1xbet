# Bot de valor (+EV) 1xBet vs Pinnacle


Aplicación de línea de comandos en Python que detecta **apuestas de valor (+EV)**
comparando las cuotas de **1xBet** contra la referencia de **Pinnacle**, envía
**alertas push al iPhone** vía [ntfy.sh](https://ntfy.sh) y guarda todo en SQLite
para gestionarlo desde un **dashboard local en Streamlit**.

Optimizado para el plan gratuito de OddsPapi: **máximo 8 consultas al día**
(250/mes), con contador persistente que impide pasarse. El catálogo de mercados
se cachea 7 días, así que solo cuesta 1 petición a la semana.

---

## Cómo funciona

```
OddsPapi ─────┐
              ├──► Pinnacle (referencia)  ──► devigging multiplicativo ──► p_real
API-Football ─┘
              └──► 1xBet (ejecución)      ──► EV = p_real · cuota − 1  ──► filtro ≥ 3%
                                                                    │
                                             Kelly fraccionado 0.25 ▼
                                                        stake ≤ 2% banca
                                                                    │
                                       OpenRouter (texto) ──► ntfy.sh ──► iPhone
                                                                    │
                                                              SQLite (PENDIENTE)
```

Hay **dos proveedores** independientes: OddsPapi (principal) y API-Football
(solo fútbol, plan aparte). Ambos entregan el mismo `EventOdds` normalizado, así
que comparten motor +EV, tope de cuota, deduplicación y base de datos.

Se analizan, de la **misma** respuesta de `/v4/odds` (sin peticiones extra):
ganador del partido (1X2 / Moneyline), totales de goles o puntos, handicaps
asiáticos/spreads y corners (totales y 1ª parte), además de tarjetas totales
cuando Pinnacle las publica. La clasificación y la línea salen del catálogo de
mercados (`/v4/markets`, cacheado): `marketType` dice la familia y el campo
`handicap` da la línea exacta, sin heurísticas. Cada mercado secundario se
empareja por **familia + línea exacta** entre Pinnacle y 1xBet, y solo se evalúa
si ambas casas cotizan la misma línea con las dos selecciones completas
(requisito para que el devigging sea correcto).

1. **Devigging multiplicativo** (Pinnacle): se convierten las cuotas a
   probabilidades implícitas y se normalizan para que sumen 1. Esa es la
   probabilidad "real" sin el margen de la casa.
   `p_i = (1/cuota_i) / Σ(1/cuota_j)`
2. **Valor esperado**: `EV = p_real · cuota_1xBet − 1`. Solo se alerta si
   `EV ≥ 0.03` (3%) **y** la cuota de 1xBet no supera `MAX_ODDS` (3.0): por
   encima de ese tope la señal se descarta, porque ahí es donde el devig
   proporcional infla el EV de los longshots.
3. **Stake**: Kelly completa `f* = (p·b − q)/b` con `b = cuota − 1`, multiplicada
   por la fracción de Kelly (`0.25`), limitada al `2%` del bankroll y redondeada
   al entero más cercano. Si el resultado es < 1 USD, no se apuesta.
4. **Deduplicación**: el índice `UNIQUE (partido, mercado)` evita repetir la
   misma alerta exacta y, antes de guardar, `exists_match()` aplica una regla
   estricta de **una sola apuesta total por encuentro**: normaliza alias de
   equipos entre OddsPapi/API-Football y exige inicios dentro de ±30 minutos.
   Si ya hay una señal pendiente o creada hoy para ese partido, se descarta
   cualquier otra oportunidad, aunque sea de otro mercado o de otra fuente.
5. **IA**: solo para las señales que pasan el filtro, OpenRouter redacta un
   mensaje breve en español (modelo principal + fallback). Si la IA falla, se
   usa una plantilla determinista, así que la alerta **siempre** sale.

---

## Requisitos

- macOS (probado con Python 3.12)
- Cuenta en [OddsPapi](https://oddspapi.io) (API key)
- Cuenta en [OpenRouter](https://openrouter.ai/keys) (API key)
- App **ntfy** en el iPhone (App Store) y un topic propio

---

## Instalación (macOS)

```bash
cd ~/Desktop/bot-1xbet

# 1. Entorno virtual
python3 -m venv .venv
source .venv/bin/activate

# 2. Dependencias
pip install --upgrade pip
pip install -r requirements.txt

# 3. Configuración
cp .env.example .env
open -e .env          # edita con TextEdit
```

### Rellenar `.env`

```ini
ODDSPAPI_API_KEY=tu_api_key_de_oddspapi
OPENROUTER_API_KEY=sk-or-v1-...
NTFY_TOPIC=mi-topic-largo-e-imposible-de-adivinar-8f3k2m
BANKROLL_INICIAL=500
TIMEZONE=America/Caracas
TIMEZONE_LABEL=VET

# Tope de cuota de la señal: si 1xBet paga MÁS que esto, se descarta la señal.
MAX_ODDS=3.0

# Solo fútbol (sportId 10). Añade ",baloncesto" para reactivar la NBA.
SPORTS_ACTIVE=futbol
# Cuotas (/v4/odds) por ejecución. Con 3 rondas al día: 1 fixtures + 2 cuotas.
MAX_ODDS_CALLS_PER_RUN=2
# Pausa antes de cada /v4/odds (segundos) para no comerse un 429.
ODDS_PAUSE_SECONDS=3

# Fuente PARALELA de fútbol: API-Football (plan aparte del de OddsPapi).
APIFOOTBALL_API_KEY=tu_api_key_de_api_football
APIFOOTBALL_ENABLED=true
APIFOOTBALL_DAILY_LIMIT=90
APIFOOTBALL_CALLS_PER_RUN=28
APIFOOTBALL_PAUSE_SECONDS=6.5
APIFOOTBALL_RATE_LIMIT_PER_MINUTE=9
APIFOOTBALL_RATE_LIMIT_WINDOW_SECONDS=62
APIFOOTBALL_STATISTICS_PATH=/fixtures/statistics

# Paper trading: liquida pendientes cuando han pasado estas horas del inicio.
AUTO_SETTLE_MIN_HOURS=2
```

- **ODDSPAPI_API_KEY**: panel de OddsPapi. Si tu plan usa otro endpoint, ajústalo
  con `ODDSPAPI_BASE_URL`, `ODDSPAPI_ODDS_PATH` y `ODDSPAPI_EXTRA_PARAMS`.
- **NTFY_TOPIC**: invéntalo (solo letras, números, `-` y `_`, máx. 64). Cualquiera
  que lo conozca puede leer tus alertas, así que trátalo como una contraseña.
  Si tu topic es privado, añade `NTFY_TOKEN`.
- **MAX_ODDS** (3.0 por defecto): tope de la cuota de **ejecución** (1xBet). Una
  señal cuya cuota lo supere se descarta antes de calcular el stake. No afecta a
  las cuotas de Pinnacle: recortar la referencia eliminaría resultados del 1X2 y
  rompería el devigging (para eso está `MAX_REFERENCE_ODDS`, 100 por defecto).
  Con `MAX_ODDS=0` el tope se desactiva.
- **ODDS_PAUSE_SECONDS** (3 s por defecto): pausa preventiva **antes de cada**
  consulta de cuotas (`/v4/odds`). Pedir cuotas justo después de `/v4/fixtures`
  hace que OddsPapi devuelva `429 Rate limit`, y ese 429 se reintenta: cada
  reintento es una petición real que se descuenta del plan de 8/día. La pausa
  cuesta 3 segundos y ahorra peticiones. No se aplica a `/v4/fixtures`, y no se
  duerme si la consulta se va a rechazar por tope o por presupuesto agotado.
  Con `0` se desactiva.
- **APIFOOTBALL_API_KEY**: clave de api-sports.io (plan gratuito: 100
  peticiones/día). Es un proveedor **independiente** de OddsPapi, con su propio
  contador en `data/apifootball_usage.json`: no consume el plan de 8/día.
- **APIFOOTBALL_ENABLED** (`true`): si es `false` o no hay clave, el bot escanea
  solo con OddsPapi y no llama a API-Football.
- **APIFOOTBALL_DAILY_LIMIT** (90): tope propio por día, por debajo de las 100
  del plan gratuito para no quedarse sin margen.
- **APIFOOTBALL_CALLS_PER_RUN** (28): consultas de cuotas por ejecución. Con 3
  rondas al día son 3 de fixtures + 84 de cuotas = 87, dentro de las 90.
- **APIFOOTBALL_PAUSE_SECONDS** (6.5 s): pausa mínima entre llamadas.
- **APIFOOTBALL_RATE_LIMIT_PER_MINUTE** (9) y
  **APIFOOTBALL_RATE_LIMIT_WINDOW_SECONDS** (62): el plan Free acepta como
  máximo 10 peticiones/minuto; el cliente deja margen con una ventana deslizante
  de 9 peticiones cada 62 s. Si aun así llega un `429`, la fuente se aborta en
  esa corrida para no gastar cuota en reintentos.

### Conectar el iPhone

1. Instala **ntfy** desde la App Store.
2. Pulsa **+** y suscríbete al topic exacto de tu `.env` (servidor `ntfy.sh`).
3. Prueba:

```bash
.venv/bin/python main.py --test-notify
```

Debe llegar una notificación con prioridad alta. Si no llega, revisa el topic y
que la app tenga permiso de notificaciones.

---

## Uso

```bash
# Prueba completa sin gastar API ni enviar push
.venv/bin/python main.py --demo --dry-run

# Carga 3 señales de ejemplo en la base de datos (para ver el dashboard)
.venv/bin/python main.py --demo --no-notify

# Escaneo real: 1 petición de fixtures + hasta 2 de cuotas de OddsPapi,
# y aparte hasta 28 consultas de cuotas de API-Football (plan independiente)
.venv/bin/python main.py

# Solo con OddsPapi, sin gastar el plan de API-Football
.venv/bin/python main.py --no-apifootball

# Escanear también baloncesto (opt-in: por defecto está desactivado)
.venv/bin/python main.py --sport futbol,baloncesto

# Backtest histórico con CSV gratuitos de Football-Data.co.uk
.venv/bin/python backtest.py
.venv/bin/python backtest.py --selftest     # solo validación del motor

# Ver presupuesto de peticiones a OddsPapi
.venv/bin/python main.py --usage

# Métricas del historial en consola
.venv/bin/python main.py --stats

# Solo auto-liquidar pendientes con API-Football (no busca cuotas nuevas)
.venv/bin/python main.py --settle-only

# Dashboard
.venv/bin/python -m streamlit run dashboard.py
# (se abre en http://localhost:8501)
```

Opciones útiles de `main.py`: `--dry-run` (no guarda ni envía), `--no-notify`
(guarda sin push), `--no-ai` (sin OpenRouter), `--bankroll 300` (banca manual),
`--sport futbol,baloncesto` (forzar deportes), `--settle-only` (solo liquidar
pendientes) y `-v` (log detallado).

### Dashboard

- **Pendientes**: botones `GANADA`, `PERDIDA`, `NULA`. La ganancia neta se calcula
  automáticamente:
  - GANADA → `stake × (cuota_1xBet − 1)`
  - PERDIDA → `−stake`
  - NULA → `0` (stake devuelto, no cuenta en el turnover)
- **Historial**: tabla filtrable, exportación a CSV, corrección de estados y borrado.
- **Métricas**: banca actual, beneficio neto, Yield, ROI, acierto, evolución de la
  banca y resultado por deporte.

Definiciones usadas:

| Métrica | Fórmula |
|---|---|
| Banca actual | `bankroll_inicial + Σ ganancia_neta` (solo resueltas) |
| Beneficio neto | `Σ ganancia_neta` |
| Yield | `beneficio / turnover × 100` (turnover = stakes de GANADA + PERDIDA) |
| ROI | `beneficio / bankroll_inicial × 100` |
| Acierto | `ganadas / (ganadas + perdidas) × 100` |

---

## Programar escaneos automáticos

OddsPapi es sensible al número de consultas. Con el plan gratuito (8/día) y
**solo fútbol** el reparto es:

| Petición | Por corrida | Total (3 rondas) |
|---|---|---|
| `/v4/fixtures` (partidos del día) | 1 | 3 |
| `/v4/odds` (cuotas) | hasta 2 (`MAX_ODDS_CALLS_PER_RUN`) | 6 |
| **Total** | **3** | **9 (tope 8)** |

Son 9 intentos sobre un tope de 8: cuando el presupuesto se agota el bot **se
detiene solo** y lo que falte se consulta en la ronda siguiente. Con las rondas
de 9:30, 13:30 y 18:00 la primera del día siempre alcanza; el aviso
`Tope de 2 consultas de cuotas por ejecucion alcanzado` en el log es normal.

> Baloncesto queda desactivado (`SPORTS_ACTIVE=futbol`) justamente para no
> repartir esas 2 consultas de cuotas entre dos deportes. Si lo reactivas
> (`SPORTS_ACTIVE=futbol,baloncesto`), cada ronda analizará menos partidos.

**launchd (recomendado en macOS)**

El agente `com.bot1xbet.runner` ejecuta el bot a las **9:30, 13:30 y 18:00**
hora local de la Mac (= VET). La copia del proyecto está en
`com.bot1xbet.runner.plist`; instálala en `~/Library/LaunchAgents/`:

```bash
cd ~/Desktop/bot-1xbet
cp com.bot1xbet.runner.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.bot1xbet.runner.plist
```

Comprueba que quedó cargado:

```bash
launchctl print gui/$(id -u)/com.bot1xbet.runner | head -20
```

Las claves del plist:

- `ProgramArguments`: `.venv/bin/python` + `main.py` (sin `zsh -lc`, así launchd
  no depende de tu shell ni de `~`).
- `WorkingDirectory`: `~/Desktop/bot-1xbet`, para que `.env`, `data/` y `logs/`
  se resuelvan igual que al ejecutarlo a mano.
- `StartCalendarInterval`: tres entradas (9:30, 13:30, 18:00). launchd usa la
  zona horaria del sistema.
- `RunAtLoad=false`: cargar el agente no lanza un escaneo inmediato.
- `StandardOutPath` / `StandardErrorPath`: `logs/launchd.log` y
  `logs/launchd.err.log`.

Para recargar tras editar el plist:

```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.bot1xbet.runner.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.bot1xbet.runner.plist
```

Para desactivarlo:

```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.bot1xbet.runner.plist
```

> **No uses cron y launchd a la vez.** Si vienes de la versión anterior con
> crontab, elimínalo: `crontab -l` (debe estar vacío) y, si no lo está,
> `crontab -r`. Si no, el bot se ejecutaría dos veces a la misma hora y
> duplicaría peticiones a las APIs.


---


## Despliegue 24/7 en la nube ($0)

Arquitectura recomendada:

```text
GitHub Actions (cron 3 rondas/dia)
        │  scan + auto-liquidacion + ntfy
        ▼
Turso Cloud (libSQL)  ◄──── Streamlit Cloud (dashboard)
```

### 1. Crear Turso y migrar

```bash
turso db create bot-1xbet
export TURSO_DATABASE_URL="$(turso db show bot-1xbet --url)"
export TURSO_AUTH_TOKEN="$(turso db tokens create bot-1xbet)"

.venv/bin/python migrate_to_turso.py --dry-run   # comprobar
.venv/bin/python migrate_to_turso.py             # copiar las 76+ señales
```

`migrate_to_turso.py` usa `INSERT OR IGNORE`, así que se puede repetir sin
duplicar filas. Si `TURSO_*` no está definido, el bot sigue usando
`data/apuestas.db` local.

El workflow usa **3 rondas diarias** (`13:30, 17:30, 22:00 UTC` =
9:30, 13:30 y 18:00 VET). No se pone cada 30/60 minutos porque el plan gratuito
de OddsPapi solo permite 8 peticiones/día y API-Football 90/día. Ajusta el cron
de `.github/workflows/bot.yml` si amplías los planes.

### 2. Secrets de GitHub

En **Settings > Secrets and variables > Actions**:

| Secret | Valor |
|---|---|
| `TURSO_DATABASE_URL` | URL de Turso (`libsql://...`) |
| `TURSO_AUTH_TOKEN` | token de Turso |
| `ODDSPAPI_API_KEY` | clave de OddsPapi |
| `APIFOOTBALL_API_KEY` | clave de API-Football |
| `OPENROUTER_API_KEY` | clave de OpenRouter |
| `NTFY_TOPIC` | topic privado de ntfy |
| `NTFY_TOKEN` | token de ntfy (opcional si el topic es privado) |

El workflow `.github/workflows/bot.yml` los inyecta exclusivamente con
`${{ secrets.NOMBRE }}`; no hay claves en el repositorio.

### 3. Streamlit Cloud

Al crear la app, selecciona `dashboard.py` como entrypoint y pega los mismos
valores en **App settings > Secrets**. El dashboard copia `st.secrets` al
entorno antes de importar `config`, y `config.py` también consulta `st.secrets`
como fallback. Usa TOML:

```toml
TURSO_DATABASE_URL = "libsql://..."
TURSO_AUTH_TOKEN = "..."
ODDSPAPI_API_KEY = "..."
APIFOOTBALL_API_KEY = "..."
OPENROUTER_API_KEY = "..."
NTFY_TOPIC = "..."
NTFY_TOKEN = ""
TIMEZONE = "America/Caracas"
TIMEZONE_LABEL = "VET"
BANKROLL_INICIAL = "500"
```

### 4. Push inicial

El proyecto no tenía git inicializado. Estos son los comandos exactos; no los
ejecuté todavía:

```bash
cd ~/Desktop/bot-1xbet
git init
git add .
git status                 # comprobar que .env, data/, logs/ y secrets no aparecen
git commit -m "Preparar bot 1xBet para GitHub Actions + Turso + Streamlit Cloud"
git branch -M main
git remote add origin git@github.com:TU_USUARIO/bot-1xbet.git
git push -u origin main
```

Después de subirlo, entra en **Actions > bot-1xbet > Run workflow** para probar
una ejecución manual. `.env`, `*.db`, `data/`, `logs/`, `tmp/`,
`.streamlit/secrets.toml` y el plist local están en `.gitignore`.

## Backtesting (¿la estrategia es rentable a largo plazo?)

`backtest.py` replica la lógica del bot sobre partidos ya jugados con los CSV
gratuitos de [Football-Data.co.uk](https://www.football-data.co.uk/):

```bash
.venv/bin/python backtest.py             # 4 ligas x 2 temporadas (descarga y cachea)
.venv/bin/python backtest.py --closing   # con cuotas de cierre reales (PSCH...)
.venv/bin/python backtest.py --price avg # con la cuota media del mercado
.venv/bin/python backtest.py --price b365   # con las cuotas reales de Bet365
.venv/bin/python backtest.py --max-odds 0   # sin tope: muestra histórica completa
.venv/bin/python backtest.py --max-odds 2.5 # tope más estricto que el del bot
.venv/bin/python backtest.py --selftest  # validación del motor, sin red
```

Método: devigging proporcional de Pinnacle → EV con la cuota más alta del
mercado → filtro EV ≥ 3% → **tope de cuota de ejecución** (`MAX_ODDS`, 3.0 por
defecto) → stake por Kelly 0.25 (máx. 2% de la banca) → liquidación con el
resultado real (`FTR`), en orden cronológico y con interés compuesto. Informa de
partidos analizados, apuestas, acierto, banca final, beneficio neto, Yield, ROI y
**máximo drawdown**. Sin `--max-odds`, el informe aplica el mismo tope que el bot
en vivo; `--max-odds 0` lo desactiva.

Resultado de la muestra incluida (2.195 partidos, temporadas 2024/25 y 2025/26):

| Variante | Tope | Apuestas | Acierto | Yield | ROI |
|---|---|---|---|---|---|
| Pre-cierre `PS*`/`Max*` | 3.0 (el del bot) | 14 | 28,6% | −37,6% | −5,0% |
| Pre-cierre `PS*`/`Max*` | sin tope | 520 | 16,5% | −7,6% | −12,7% |
| Cierre `PSCH*`/`MaxCH*` | 3.0 (el del bot) | 130 | 43,9% | −6,6% | −7,9% |
| Cierre `PSCH*`/`MaxCH*` | sin tope | 619 | 22,3% | −8,8% | −23,7% |
| Bet365 `B365*` | sin tope | 64 | 9,4% | −39,6% | −6,6% |
| Bet365 `B365C*` | sin tope | 43 | 18,6% | −30,7% | −7,4% |

Sensibilidad al tope de cuota (cuotas pre-cierre, `--max-odds`):

| Tope | Apuestas | Acierto | Cuota media | EV medio | Yield | ROI | Neto |
|---|---|---|---|---|---|---|---|
| sin tope | 520 | 16,5% | 8,11 | +8,10% | −7,6% | −12,7% | −63,71 |
| 3.0 (el del bot) | 14 | 28,6% | 2,39 | +6,11% | −37,6% | −5,0% | −24,82 |
| 2.8 | 9 | 33,3% | 2,06 | +7,15% | −39,3% | −4,2% | −20,82 |
| 2.5 | 8 | 37,5% | 1,98 | +7,65% | −36,9% | −3,8% | −18,82 |

Lectura de las dos tablas:

- **El tope hace lo que promete**: elimina los longshots. Con cuotas pre-cierre
  el acierto sube del 16,5% al 37,5% y la pérdida absoluta baja de −63,71 a
  −18,82 USD.
- **Pero con cuotas pre-cierre el Yield empeora** (−7,6% → −37,6%): al recortar
  cuotas altas el turnover se desploma (de 844 a 51 USD) y quedan sólo las
  apuestas de cuota ~2, donde el `Max` del mercado es menos alcanzable todavía.
- **La combinación sensata es cierre + tope**, que con 130 apuestas da 43,9% de
  acierto y −6,6% de Yield: el mejor resultado de toda la muestra, aunque sigue
  siendo negativo. Es decir, el tope no crea ventaja; sólo evita el peor extremo
  del sesgo favorito-longshot.

Interpretación honesta: el EV teórico sale positivo (+5-8%) pero **no se
materializa**. Dos motivos conocidos:

1. La cuota `Max` es el máximo entre ~15 casas: no puedes conseguirla en todas
   las apuestas y sobreestima lo que dará tu casa, sobre todo en cuotas altas.
2. El devig proporcional sobreestima la probabilidad de los "longshots"
   (sesgo favorito-longshot): sin tope, casi todas las apuestas acaban en el
   visitante o el empate con cuota mediana ~6,5.

Por eso existen `--price avg` y `--price b365`, que repiten la simulación con
precios que **sí se pueden conseguir**: con la cuota media sólo aparecen 19
apuestas en 2.195 partidos (yield −42,4%), y con Bet365 (una casa real concreta)
64 apuestas y un yield de −39,6%. Es decir: el +5-8% de EV teórico no es una
ventaja explotable, es el reflejo de que el bot sólo encuentra "valor" donde la
cuota máxima es inalcanzable.
Tómalo como lo que es: una muestra de 2 temporadas, sin córners/tarjetas y sin
la cuota real de 1xBet.

---

## Estructura

| Archivo | Función |
|---|---|
| `.env` / `.env.example` | Claves y parámetros |
| `config.py` | Configuración central (EV 3%, Kelly 0.25, stake máx. 2%, tope de cuota `MAX_ODDS` 3.0, deportes, zona horaria) |
| `timeutil.py` | Fechas en hora de Venezuela (UTC-4): UTC de OddsPapi → `YYYY-MM-DD HH:MM VET` |
| `team_names.py` | Normalización de equipos y matching entre fuentes (±30 min) |
| `oddspapi_client.py` | Cliente API + parser flexible + presupuesto de peticiones |
| `api_football_client.py` | Fuente paralela de fútbol (API-Football v3) con presupuesto propio |
| `math_engine.py` | Devigging, EV, Kelly, stake |
| `ai_filter.py` | Redacción de alertas con OpenRouter + fallback |
| `database.py` | SQLite/Turso `apuestas.db`, deduplicación, liquidación y métricas |
| `db_backend.py` | Selección automática SQLite local o Turso Cloud |
| `state_store.py` | Contadores de presupuesto en JSON local o tabla `bot_state` de Turso |
| `migrate_to_turso.py` | Copia idempotente de SQLite local a Turso |
| `notifier.py` | Push a ntfy.sh (`--test` incluido) |
| `dashboard.py` | Panel Streamlit |
| `main.py` | Orquestador + CLI |
| `auto_settler.py` | Auto-liquidación de pendientes con API-Football |
| `backtest.py` | Validación histórica con CSV de Football-Data.co.uk |
| `data/` | `apuestas.db`, `api_usage.json`, `markets_cache.json`, `backtest_cache/` (se crean solos) |
| `logs/` | `bot.log` (rotativo) |

Cada módulo tiene autotest:

```bash
.venv/bin/python timeutil.py         # zona horaria (UTC-4) y conversion UTC -> VET
.venv/bin/python math_engine.py
.venv/bin/python database.py
.venv/bin/python oddspapi_client.py
.venv/bin/python api_football_client.py   # parser de API-Football + presupuesto
.venv/bin/python auto_settler.py     # matching + liquidacion de mercados
.venv/bin/python test_pregame_filter.py  # filtro estricto pre-partido
.venv/bin/python test_duplicate_dedup.py # alias entre OddsPapi/API-Football
.venv/bin/python test_turso_rows.py     # filas Turso compatibles con sqlite3.Row
.venv/bin/python ai_filter.py        # muestra la alerta redactada
.venv/bin/python notifier.py --test
.venv/bin/python backtest.py --selftest
```

---

## Presupuesto de la API

- `DAILY_REQUEST_LIMIT=8` y `MONTHLY_REQUEST_LIMIT=250`.
- El contador se guarda en `data/api_usage.json` y se reinicia solo cada día/mes
  a las `00:00` de Venezuela (`America/Caracas`, UTC-4), no a medianoche UTC.
- Cada reintento cuenta como petición (es un request real al proveedor).
- Si el límite se agota, el bot se detiene con un mensaje claro en lugar de
  fallar en silencio.
- Para reiniciar el contador manualmente: `rm data/api_usage.json`.

---

## Fuente paralela: API-Football (solo fútbol)

OddsPapi se queda corto: con 2 cuotas por ronda solo mira 2 partidos. Para
ampliar cobertura **sin tocar su plan**, el bot consulta además
[API-Football](https://www.api-football.com/) (api-sports.io), que tiene un
plan gratuito de 100 peticiones al día con su propio contador
(`data/apifootball_usage.json`).

No es un segundo bot: sus cuotas entran en el **mismo** motor +EV, con el mismo
`MAX_ODDS`, la misma deduplicación y la misma base de datos. Una señal de
API-Football es indistinguible de una de OddsPapi en el dashboard.

### Flujo (1 fixtures por día + 1 consulta por partido)

```ini
GET /fixtures?date=HOY&status=NS        # 1 petición: índice de partidos sin empezar
GET /odds?fixture=<id>                  # 1 petición por partido: todas las casas
```

No se pagina `/odds?date`: el plan Free limita `page` a un máximo de 3, así que
la mayor parte de la jornada quedaría fuera. Con `/odds?fixture=<id>` cada
petición trae Pinnacle y 1xBet completos de ese partido, sin límite de página.

Se ordenan los partidos por hora de inicio y se consultan los más próximos
hasta `APIFOOTBALL_CALLS_PER_RUN` (28). Si los que quedan hoy no llenan la
corrida, se añade el día siguiente con otra petición de `/fixtures`. Cada
corrida gasta como máximo 1 + 28 = 29 peticiones; las 3 rondas de launchd
suman 87 de las 90 diarias.

`/fixtures` sigue siendo necesario porque `/odds` solo devuelve el `id` del
partido (sin nombres de equipos) y el índice `status=NS` descarta los partidos
que ya empezaron.

### Mercados que se extraen

| Nombre en API-Football | Clave interna | Resultados |
|---|---|---|
| `Match Winner` | `h2h` | HOME / DRAW / AWAY |
| `Goals Over/Under` | `total_goals:<línea>` | OVER / UNDER |
| `Asian Handicap` | `spread:<línea>` | HOME / AWAY |
| `Corners Over Under` | `total_corners:<línea>` | OVER / UNDER |
| `Cards Over/Under` | `total_cards:<línea>` | OVER / UNDER |

### Tres trampas verificadas con datos reales

1. **Ámbitos mezclados.** La misma casa publica `Match Winner`, `Corners 1x2`,
   `Home Corners Over/Under`, `Away Corners Over/Under`, `Corners Asian
   Handicap`, `Cards Asian Handicap` y `Total - Home`. Si se clasifican por
   palabra suelta, el 1X2 de córners acaba dentro de `h2h` y los córners de un
   solo equipo dentro de `total_corners`: el devigging compara mercados que no
   son y salen EVs falsos de +59% con cuotas casi idénticas. El clasificador
   aplica primero una lista negra de ámbito (`home`, `away`, `half`, `1st`,
   `2nd`, `1x2`, `result`, `race to`, `both teams`...) y solo después asigna
   familia.

2. **Signo del handicap.** En `Asian Handicap` la pareja de un mercado son
   `Home +0.25` y `Away +0.25` **con el mismo número** (sus probabilidades
   implícitas suman ~1.04). Invertir el signo del lado visitante empareja
   selecciones contrarias: era el origen de señales de +59% con 2.31 frente a
   2.30. La clave es el número tal cual.

3. **Formato de la línea.** La misma línea llega como `"10"` en Pinnacle y
   `"10.0"` en 1xBet (o `"+0"` y `"-0"`). Sin canonizar (`"10.0"` → `"10"`,
   `"-0"` → `"0"`) esos mercados quedan partidos en dos claves y nunca se
   emparejan.

Además se descartan las líneas degeneradas (cuota `1.00`, típicas de handicaps
imposibles) y, si una casa no cotiza la misma línea con las dos selecciones, el
mercado no se evalúa.

### Presupuesto

- Contador propio por día en `data/apifootball_usage.json`, con reinicio a las
  `00:00` de Venezuela. Se puede borrar para reiniciarlo.
- `APIFOOTBALL_DAILY_LIMIT=90` deja 10 de margen sobre las 100 del plan.
- `APIFOOTBALL_CALLS_PER_RUN=28` reparte el plan entre las rondas: 3 rondas =
  3 + 84 = 87 peticiones.
- El tope por corrida cuenta **solo** consultas de cuotas (la de `/fixtures` no
  gasta cupo).
- Si una fuente falla, la otra sigue: un error de API-Football no tumba el
  escaneo de OddsPapi ni al revés.
- `--no-apifootball` desactiva la fuente en una ejecución concreta; `--demo`
  nunca la consulta.

---

## Auto-liquidación de paper trading

Al inicio de cada **escaneo real** (no en `--demo` ni `--dry-run`), el bot
intenta liquidar las señales `PENDIENTE` cuyo partido ya debería haber
terminado: más de `AUTO_SETTLE_MIN_HOURS` (2 h por defecto) desde `inicio`, o
cuya fecha ya pasó.

- Consulta `GET /fixtures?date=YYYY-MM-DD` **una vez por fecha UTC**, sin
  `search`, y empareja ambos equipos con nombres normalizados (quita `W`, `FC`,
  `PR`, `SP` y palabras de club).
- `FT` / `AET` / `PEN`: liquida 1X2, goles Over/Under (push en líneas enteras y
  mitades en `.25/.75`), ambos marcan y hándicap asiático.
- Córners y tarjetas: pide `/fixtures/statistics?fixture=<id>`; para 1ª parte
  usa `half=true` y lee `statistics_1h` de los dos equipos. Si la estadística no
  existe, la señal sigue `PENDIENTE` con un aviso en el log.
- `PST` / `CANC` / `ABD`: pasa a `NULA`.
- `NS`, `1H`, `HT`, `2H`, etc.: no se toca.

Comandos y accesos:

```bash
.venv/bin/python main.py --settle-only   # solo liquidar, sin nuevas cuotas
.venv/bin/python auto_settler.py         # tests del auto-liquidador
```

El dashboard tiene el botón **“Auto-liquidar pendientes”** en la barra lateral.
Todas las peticiones pasan por `ApiFootballBudget` y por el limitador de
9 peticiones cada 62 segundos (pausa mínima de 6.5 s).

---

## Notas importantes

- **OddsPapi v4.** El cliente usa el flujo verificado de v4:

  ```ini
  ODDSPAPI_FIXTURES_PATH=/v4/fixtures
  ODDSPAPI_ODDS_PATH=/v4/odds
  ODDSPAPI_MARKETS_PATH=/v4/markets
  ODDSPAPI_AUTH_MODE=query
  ODDSPAPI_SPORT_ID_FUTBOL=10
  ODDSPAPI_SPORT_ID_BALONCESTO=11
  ODDSPAPI_EXTRA_PARAMS={"oddsFormat": "decimal"}
  ```

  1. `GET /v4/fixtures` (1 petición, ventana `from`/`to` de 24 h) → partidos
     `Pre-Game` con `hasOdds`.
  2. `GET /v4/odds?fixtureId=...&bookmakers=pinnacle,1xbet` (1 petición por
     partido).
  3. `GET /v4/markets` (1 petición **cada 7 días**, cacheada en
     `data/markets_cache.json`): catálogo con `marketType`, `period` y la línea
     exacta (`handicap`) de cada `marketId`.

  El JSON real de cuotas trae `markets` como dict `{marketId: {...}}` y
  `outcomes` como dict `{outcomeId: {...}}`, sin nombres legibles y con la cuota
  en `players["0"]["price"]`. Por eso el catálogo es la fuente de verdad para
  clasificar el mercado y leer la línea; si falta (p. ej. `USE_MARKET_CATALOG=false`)
  se usa un parser heurístico por nombres como respaldo. También se respetan
  `marketActive`, `players["0"]["active"]`, `suspended` y `bookmakerIsActive`.
  Comprueba la primera respuesta con `python3 main.py -v` y revisa los logs.
- **Zona horaria (Venezuela, UTC-4).** Todo lo que el bot guarda o muestra usa
  `America/Caracas` con la etiqueta `VET`, que es lo que fija el `.env` de este
  proyecto (`TIMEZONE` y `TIMEZONE_LABEL`). Ojo: si esas variables faltan,
  `config.py` cae en su valor de reserva `America/Argentina/Buenos_Aires` / `ART`
  (UTC-3), así que conviene tenerlas siempre puestas:
  - `startTime` de OddsPapi viene en **UTC** y se convierte a
    `YYYY-MM-DD HH:MM VET` (p. ej. `2026-11-14T00:00:00.000Z` → `2026-11-13 20:00 VET`)
    en SQLite (`inicio`), en la push de ntfy y en el dashboard.
  - `fecha` de la señal, `ultima_peticion` y los logs usan hora local, no la del
    sistema (el formatter de logging se fuerza a `VET`).
  - El **reinicio diario/mensual** del presupuesto (`data/api_usage.json`) usa el
    día local: a las `00:00 VET`, no a medianoche UTC.
  - La conversión es idempotente: aplicar `format_kickoff()` a un valor ya
    formateado no lo altera, y las fechas ingenuas del historial antiguo se
    dejan intactas (`python3 timeutil.py` muestra ejemplos y tests).
- **Modelos de IA.** Los nombres `openai/gpt-6-luna` y
  `deepseek/deepseek-v4.1-flash` se usan por defecto tal y como se pidieron. Si
  OpenRouter devuelve 404 (modelo no disponible), el sistema prueba el fallback
  y, si tampoco existe, envía el texto generado por plantilla. Puedes cambiar
  los modelos en `.env` (`OPENROUTER_MODEL`, `OPENROUTER_FALLBACK_MODEL`).
- **Cuotas 1xBet**: verifica en la app que la cuota sigue disponible antes de
  apostar; las cuotas se mueven y OddsPapi puede ir unos minutos por detrás.


- **Mercados soportados**: ganador del partido (3 vías en fútbol; 2 vías en
  baloncesto, desactivado por defecto con `SPORTS_ACTIVE=futbol`), totales de
  goles/puntos, handicaps asiáticos/spreads, corners
  (totales y 1ª parte) y tarjetas totales. Los secundarios son de 2 vías y solo
  se evalúan si Pinnacle y 1xBet cotizan la **misma línea** con las dos
  selecciones completas; si falta una línea o no coincide, se descarta (mejor
  perder una señal que calcular un EV sobre un mercado mal emparejado).
- **Tarjetas**: dependen de que Pinnacle publique `totals-bookings`. En las
  pruebas reales (Colombia-Chile) Pinnacle no ofrecía ese mercado (solo 1xBet),
  así que la línea se descarta: sin referencia Pinnacle no hay devigging fiable
  y comparar 1xBet consigo mismo no tiene sentido.
- **Líneas de 1ª parte y team totals** quedan fuera salvo corners de 1ª parte:
  etiquetarlas como partido completo produciría EV falsos. Las líneas partidas
  (`-0.5/1`) también se descartan por ambiguas.
- **Riesgo**: +EV no significa ganar siempre. Con 3% de ventaja y stakes del 2%
  necesitas cientos de apuestas para que la varianza se diluya. No aumentes el
  stake por rachas. Apuesta solo lo que puedas permitirte perder.

---

## Solución de problemas

| Síntoma | Solución |
|---|---|
| `ODDSPAPI_API_KEY vacia` | Rellena `.env` o usa `--demo` |
| `HTTP 401/403` de OddsPapi | Clave incorrecta o plan sin acceso a Pinnacle/1xBet |
| `Limite diario alcanzado` | Espera al día siguiente o sube `DAILY_REQUEST_LIMIT` |
| `Rate limit 429 en OddsPapi` en el log | Si aparece de vez en cuando, el bot espera y sigue. Si se repite, sube `ODDS_PAUSE_SECONDS` (p. ej. `5`): cada 429 reintentado gasta una petición del plan |
| No llega la push | `python3 main.py --test-notify`; revisa topic y permisos de la app |
| `ntfy respondio HTTP 401` | Topic privado: añade `NTFY_TOKEN` |
| Horas desfasadas (p. ej. 4 h) o `TIMEZONE` no válido | Revisa `TIMEZONE=America/Caracas`; `python3 timeutil.py` muestra la hora y el offset activos |
| Dashboard sin datos | `python3 main.py --demo --no-notify` |
| `streamlit: command not found` | Usa `.venv/bin/python -m streamlit run dashboard.py` |
| OpenRouter 404 | Cambia `OPENROUTER_MODEL` por un modelo disponible en tu cuenta |
| `API-Football: sin APIFOOTBALL_API_KEY` | Es opcional: rellena la clave o ignóralo, el bot sigue con OddsPapi |
| `API-Football rechazo la clave (HTTP 401)` | Clave incorrecta o plan caducado en api-sports.io |
| `API-Football devolvio 429` | El cliente ya limita a 9 peticiones/62 s; si aun aparece, otra instancia está usando la misma clave y la fuente se aborta para no gastar cuota |
| `API-Football: sin eventos con cuotas` | Normal si la jornada ya terminó; `--verbose` muestra cuántas páginas y partidos se miraron |
| `Limite diario de API-Football alcanzado` | Espera al día siguiente, sube `APIFOOTBALL_DAILY_LIMIT` o borra `data/apifootball_usage.json` |
