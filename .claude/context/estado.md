# Contexto: Estado actual y pendientes

> Foto del proyecto **hoy**, corta a propósito (se lee al inicio de cada sesión). Se **reescribe**, no se acumula:
> lo histórico va a `historial.md` (las "Novedades" viejas están al final, en "Archivo de estado.md"), las
> decisiones a `decisions.md` (leer solo la sección que haga falta, ver su índice). Contenido al día hasta
> **2026-12-08** (panel editable, corazonadas, rangos de apertura); achicado el 2026-11-18.

## Cómo trabajar barato

Tareas chicas directo, sin subagentes; agentes solo para trabajo grande y, si es rutina, con modelo liviano (Sonnet);
nada de polling; revisar una vez por semana (lunes, con la revisión semanal). No leer `decisions.md` ni `historial.md`
enteros: buscar con grep y leer el tramo. El grafo usa la API de Anthropic (se paga aparte del plan de Claude, con tope de US$5 por semana).

## Dónde corre: en la Mac desde 2026-12-07 (VM Lima `heatsignal`)

Migrado de la PC (WSL) a una Mac Intel (macOS 12.6, i7 4 núcleos, 16 GB) con `deploy/mac/`; ver
`migracion-mac.md`. Todo corre en una **VM Ubuntu 24.04 de Lima** (`heatsignal`, QEMU: `vz` exige macOS 13+;
3 CPU, 8 GiB, disco 60 GiB, arranca al iniciar sesión) como **servicios de usuario** (`systemctl --user`, linger):
- Mismas rutas que en la PC: `~/heatsignal/` (`backend`, `deploy` y `freqtrade` son symlinks al repo), `data/` vino
  en el paquete (hueco de datos del 2026-12-04 al 2026-12-07 04:22 -03), `.env` es el de la PC + `FRED_API_KEY`.
- Puertos reenviados por Lima a la Mac: panel `127.0.0.1:18001`, FreqUI Donchian `18081`, Freqtrade de hipótesis
  `18082`, demo de Bybit `8083`, bot manual `18084` (`heatsignal-freqtrade-manual`, dry-run).
- Límites de memoria subidos con overrides (`~/.config/systemd/user/<unidad>.service.d/memoria.conf`, fuera de git):
  `heatsignal-freqtrade-hyp` 900M/1G (con 500M/550M lo mataba el OOM) e `heatsignal-ingestion` 1500M/1800M
  (tope de trades en memoria subido a 600k en `storage/memory.py`).
- **Swap de 8 GiB desde el 2026-12-31** (`/swapfile`, en `fstab`, `vm.swappiness=10` en
  `/etc/sysctl.d/99-heatsignal-swap.conf`). La VM no tenía swap, y sin swap el OOM killer no deja rastro: ni
  traceback, ni código de salida, ni mensaje. Una corrida del laboratorio con los 7 símbolos murió así el
  2026-12-30 después de 20 minutos y el archivo de salida sólo tenía los warnings de OpenBLAS; el contador
  `oom_kill` de `/proc/vmstat` fue lo único que lo delató. `swappiness=10` a propósito: el swap es red de
  seguridad, no memoria de uso diario — esta VM ya gasta ~62 % del tiempo en kernel por entrada/salida y
  paginar de rutina la hundiría más.
- **Memoria del laboratorio** (medida el 2026-12-30 con `/usr/bin/time -v`, `funding-prepago-v3`): pico ≈
  1,1 GB de base + 0,9 GB por símbolo (1 símbolo 2,0 GB en 6:55; 3 símbolos 3,8 GB en 17:05), así que los 7
  pedían ≈ 7,4 GB y con los servicios encima no entraban en los 7,9 GB de RAM. Es el OOM que ya avisaba el
  comentario de `lab/run.py` ("el resultado minuto a minuto de cada combinación pesa GBs").
- Git en la VM con clave SSH propia (`heatsignal-vm-mac`); identidad `nahuelbrizu`.
- En la Mac: Homebrew 7 + QEMU 11.1.4 compilado (sin bottles para Monterey; `p11-kit` desde el tap local
  `local/fix` sin tests, que se cuelgan en macOS 12), Lima 2.3.0 binario en `~/.local/lima-2.3.0`,
  `~/.lima/_config/default.yaml` con `vmType: qemu`.
- Freqtrade 2026.9 en `~/freqtrade/.venv`.
- Worker del laboratorio en **cola local** (`heatsignal.lab.worker --local`, timer cada 5 min; unidad versionada en
  `deploy/pc/heatsignal-lab-worker.service`): toma los pedidos de `~/heatsignal/data/heatsignal_eval.sqlite` y deja
  el resultado en `~/heatsignal/data/lab_requests/`, sin SSH.
- `paper-compare` en **modo local** (`heatsignal.lab.paper_compare --upload --local --since 2026-11-18`: la ventana
  arranca cuando Freqtrade volvió a correr, para que el hueco no infle el timing; timer semanal dom 01:00; unidad
  versionada en `deploy/pc/`): lee `~/heatsignal/data/freqtrade_dryrun.sqlite` en solo lectura y copia
  `compare_<fecha>.json` + `paper_summary.json` a `~/heatsignal/data/`.
- Fuera de la Mac (era el túnel a la VM de GCP): `heatsignal-tunnel`.
- LLM del grafo: Anthropic (`ANTHROPIC_API_KEY` en `~/heatsignal/.env`, cobra por uso, aparte del plan de Claude).
- **Grafo cada hora (2026-11-19)**: `HEATSIGNAL_ANALYSIS_MODE=hourly`, todo en Haiku 5.5 (~US$0,024 por ciclo medido,
  ~US$2,9 por semana), cierre de cada vela 1h + sesiones; 18 estrategias activas: 8 de 1h + 10 nuevas de 2h/4h
  (`backend/strategies/*-2h`, `*-4h`; decisions.md "Grafo cada hora"). Cada ciclo deja, por cripto, la decisión
  y por qué no entró cada estrategia.
- **Bot paper: enviar estrategias desde el panel (2026-11-19)**: Bot paper -> "Enviar estrategias del laboratorio al
  bot" (ordenadas por Sharpe OOS; entran como seguimiento). El laboratorio se publica solo al panel local despues de
  cada pasada del worker (`lab.publish --local --if-changed`).
- **En vivo (2026-11-19)**: velas de 5m/15m cerradas con los bars_1m propios (`features/live.py`); panel "En vivo"
  sigue cada hipotesis abierta con alertas de codigo; el Analista de Contexto recibe una linea por cripto. No abre ni
  cierra hipotesis.
- **Demo de Bybit (2026-11-20, armada, falta la clave)**: `heatsignal-freqtrade-bybitdemo` (deshabilitado hasta que
  el usuario pegue la clave demo en `freqtrade/config.bybitdemo.secrets.json`; ExecCondition lo frena con el marcador
  PEGAR_) corre donchian-ensemble-v1 en la demo de Bybit, API :8083. Panel Paper trading -> "Demo de Bybit".
- **Intradia de Bybit (2026-12-31)**: `heatsignal-freqtrade-bybit30m` (API :8085) y `heatsignal-freqtrade-bybit1h`
  (API :8086) corren `donchian-intradia-30m-v1` y `-1h-v1`: la MISMA regla del canal que el bot de 4h pero con los
  canales contados en velas de 30m/1h, o sea horizonte de 3,3 y 6,7 dias en vez de 26,7. Pedido del usuario: mas
  muestra con que entrenar a los traders. **En dry-run**, no en la demo: la cuenta demo tiene UNA posicion por
  simbolo y con ordenes reales se pisarian el TP/SL con el bot de 4h (`tpslMode: Full` aplica a la posicion
  entera). El de 4h queda como control de ejecucion real. Sin claves de Bybit (dry-run lee datos publicos); el
  usuario y la clave de FreqUI los arma `deploy/gen-freqtrade-intradia-secrets.sh`. Banda del stop por
  temporalidad: 30m [0,93 %, 2,94 %], 1h [1,43 %, 4,10 %]. Panel Paper trading -> "Intradia 30m/1h".
  Pendiente: medirlas en el laboratorio (estan en el catalogo como `-v3`, `backtestable=True`).
  **Bug encontrado y arreglado el mismo dia**: `TAG_RE` en `DonchianEnsembleV2.py` pedia 3 a 5 digitos, o sea
  que daba por sentado un stop de 1 % o mas. En 30m el piso de la banda son 92,5 bps (dos digitos): TRX, el
  simbolo de menos volatilidad, entro con `dch:92`, el regex no lo reconocio como tag propio y `custom_exit`
  cerro la operacion a los 16 segundos por "tag invalido". Pasado a `{1,5}`: quien decide si el numero es
  plausible es TAG_MIN/TAG_MAX, no la cantidad de digitos. `test_donchian_intradia.py` ata ahora el regex a
  todas las bandas medidas. En 1h no se habria visto nunca: su piso son 143 bps, tres digitos.
- **Alertas de oportunidad (2026-11-21, fase 3)**: timer `heatsignal-alerts` cada 5 min -> `data/alerts.sqlite`;
  panel "Oportunidades" (mandar a la demo / descartar / automatico por estrategia). Ejecutor (fase 4) en una cuenta
  demo de Bybit APARTE: falta que el usuario cree la subcuenta y pegue la clave en
  ~/heatsignal/secrets/bybit_demo_alertas.json; hasta entonces lo mandado queda en cola (candado: 'sin clave').
- **Estrategias generadas (2026-11-21, fases 1 a 4)**: constructor por bloques `lab/builder.py` (registro
  `data/lab_generated.jsonl`); el agente de investigacion propone hasta 5 por semana (lunes 02:00 UTC, agente v4) que
  se validan, registran y van solas al laboratorio; panel Laboratorio -> "Estrategias generadas" e Investigacion.
- **La Mac no puede suspenderse**: enchufada tiene `sleep 0`; es notebook, así que cerrar la tapa la duerme y
  corta los datos (en la PC las suspensiones de Windows dejaban huecos).
- **Macro OK (2026-12-07)**: en la Mac resuelve `gamma-api.polymarket.com` y se cargó `FRED_API_KEY`;
  Polymarket y FRED con `status: ok`.
- **Tope de LLM (2026-11-18, pedido del usuario):** US$5 por semana para todo lo que se analiza (grafo + lecciones +
  investigación), y LLM solo lunes a viernes UTC (`HEATSIGNAL_LLM_WEEKLY_USD=5`, `HEATSIGNAL_LLM_DAYS=0-4`).
  `agents/spend.py`: cada llamada anota tokens y costo de lista en `~/heatsignal/data/llm_spend.sqlite`; al llegar
  al tope (o en fin de semana) los ciclos quedan `no_llm` con el motivo y las lecciones se escriben por código.
  Panel: "Gasto LLM de la semana" en el Resumen. Lo gastado antes de 2026-11-18 ~04:20 UTC no quedó anotado.
  Vertex `AQ.` del proyecto 985048017093 guardada comentada (falta habilitar aiplatform.googleapis.com).
- **Investigación semanal** (Claude Managed Agents, beta; `heatsignal.research.managed`): agente Haiku 5.5 con
  esfuerzo bajo, red `limited` a sitios de investigación (`HOSTS`), permiso `auto`, **tope US$0,05 por corrida**
  (pedido del usuario: web_search cuesta US$0,01, así que ≤ 2 búsquedas + API de arXiv por web_fetch, sin
  evaluador de rúbrica); activo desde 2026-11-18, lunes 02:00 UTC. Recibe `contexto.md` generado desde
  `lab_summary.json` y deja `informe.md`. Solo propone. Timer
  `heatsignal-research` (diario 01:30 UTC + lunes cada hora) refresca el contexto, baja informes a
  `~/heatsignal/data/research/` y niega llamadas que quedaron esperando aprobación. Panel `#/investigacion`. IDs
  en `~/heatsignal/data/research/managed.json`. Comandos: `provision`, `run-now`, `pause`, `unpause`, `sync`, `status`.
- Hueco en la prueba hacia adelante: del 2026-10-25 al 2026-11-18 (el paperbot lo registró como `hueco`, 575 h
  sin simular). Las -v2 arrancaron después del respaldo y quedaron sin su estado del 26/10.
- Si WSL se apaga, todo se detiene: la PC tiene que estar prendida y WSL corriendo.

Lo de abajo describe lo que corría en la VM; en la PC es igual salvo lo indicado arriba.
- **Panel editable (2026-12-08)**: Paper trading -> operaciones manuales al bot manual (dry-run, largo y corto) o
  a la demo de Bybit (solo largo), con revisión de riesgo y límites editables (versionados); **Corazonadas**
  (`#/corazonadas`, máquina del tiempo timemachine-v1, se guardan antes del resultado y se resuelven solas);
  Resumen -> actividad de cada servicio y timer con su log; Estrategias -> pausar/reanudar/archivar y versión
  nueva; Laboratorio -> cancelar/editar/reenviar pedidos; Hipótesis y ciclos -> notas y etiquetas; Análisis ->
  conclusión del CIO como tercer turno del debate; Sesiones -> rangos de apertura (orb-v1, descriptivo). Todo con
  nota en `data/panel_actions.sqlite` (append-only). Detalle: decisions.md "Panel editable".

## Qué corre solo

VM e2-medium 4 GB / 20 GB, todo systemd; acceso por túnel permanente (`conexion.md`). Código en la rama
`ingestion-binance-bybit`; deploy = `git archive` + `scp` (manual).
- Ingesta 4 exchanges (Binance, Bybit, OKX, Hyperliquid; 7 criptos) + panel :8000 (SPA en `api/static/app/`,
  API en `api/API.md`; MemoryMax 1200M).
- Grafo `graph-v2-cio`, 4 sesiones/día (en la PC además cada hora, ver arriba): 4 analistas → debate → CIO → CRO (vetos por
  código) → registro → redactor. 8 estrategias de 1h (5 tendencia + 3 lateralidad). Veredictos en `cio_verdicts`.
  El Analista de Contexto recibe macro (~320 tokens) y "Mundo" (16 feeds, `newstopics-v1`).
- Puente hipótesis → Freqtrade de hipótesis (:8082) y Freqtrade Donchian (:8081, FreqUI); ambos dry-run, sin -v2.
- Paperbot horario (:02): 30 estrategias + sus -v2 con SL/TP obligatorio (stop 3 ATR 8–20 %, objetivo 2×; desde
  2026-10-26). **Prueba hacia adelante desde 2026-10-20**: 3 principales (ruptura long / short / neta), criterio a
  3 meses (**2027-01-20**: Sharpe > 0 y > canasta) y 6 meses (p ≤ 0,05); parada P95/P99 en
  `paperbot/parada_preregistrada.json`.
- Timers: macro (:07), evaluación (5 min), archivado a Drive (80 %), historia 00:20, respaldo dom 03:00, revisión
  semanal lun 00:30 UTC (`#/semanal`). En la PC: worker del laboratorio (5 min) y paper-compare (dom 01:00).

## Resultados clave

- Laboratorio: 123 pruebas (lotes 1–6 + short). Ninguna pasa el listón (Romano–Wolf; mejor p 0,145). Tendencia LONG
  (rupturas 10–55 d, tsmom 28 d) Sharpe ~1–1,3 y robusta; las 12 short, negativas. Holdouts abiertos: ninguno confirma.
- Meta-modelo (etapas 0–3): sin señal (AUC ≤ 0,53); no pasa a etapa 4. Reintentar solo con datos o features nuevas
  pre-registradas.

## Pendientes del usuario

- **Fin de noviembre 2026:** decidir plata mínima real tras el paper y un listón previo para tendencia
  (`research/consulta-trader.md`); stop de catástrofe (propuesta 3 ATR, piso 8 %, techo 20 %).
- Seguridad VM: deletion protection; borrar `default-allow-rdp`; más adelante SSH solo por IAP.
- Rotar keys pegadas en el chat (Anthropic, Gemini, Vertex `AQ.`, FRED).
- Listón del programa (SR0): opción a/b/c (`decisions.md`, "Abiertas").
- 8 familias nuevas para el grafo (propuestas, sin hacer); métricas de tokens del grafo (baja prioridad).
- METAL (¿MTL?), lectura de ToS de exchanges.

## A vigilar

- El CRO veta por "hueco real" (p. ej. "trades: sin datos de bybit"): si veta seguido, revisar `features/gaps.py`.
- Noticias "Mundo": economía con pocos titulares, política con ruido local.

## Pendientes técnicos (resumen; detalle en el archivo de `historial.md`)

Refusals/fallback del LLM por nodo; OI de Binance; `reconnects` por hook explícito; supuesto de costos 10 bps;
calibrar `regime-v1`; deploy repetible; endpoints públicos, dashboard Next.js y reporte diario (Fase 4, sin iniciar).
