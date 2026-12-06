# Contexto: Migración a la Mac (preparada el 2026-12-03/04)

> Para el Claude Code que siga el proyecto en la Mac. Leer **antes** de tocar nada si estás en la Mac o en la VM `heatsignal`.

## Cómo queda armado

- HeatSignal depende de systemd (servicios + timers `heatsignal-*` de usuario), así que en la Mac corre dentro de una
  **VM Ubuntu 24.04 con Lima** llamada `heatsignal`: usuario `nahue`, home `/home/nahue`, las mismas rutas que en la PC
  (`~/heatsignal`, `~/heatsignal-lab`, `~/criptoBoty/heatsignal`, `~/freqtrade/.venv`). Sin carpetas compartidas con la Mac.
- Lima reenvía a la Mac los puertos de `127.0.0.1` de la VM: panel **http://127.0.0.1:18001**, FreqUI Donchian `18081`,
  Freqtrade de hipótesis `18082`, demo de Bybit `8083`. En la Mac no hay reserva de puertos de Hyper-V.
- Lo armó `deploy/mac/`:
  - `empaquetar.sh` (en la PC vieja) genera **un solo archivo** `heatsignal-mac.sh`: código, `data/`, laboratorio,
    claves, config de rclone, unidades systemd y memoria de Claude. Las bases se copian en caliente con la API de backup de SQLite.
    `--frenar` apaga la PC vieja y `--reactivar` la vuelve a prender.
  - `heatsignal-mac.sh` (en la Mac): pregunta si la PC ya está apagada, instala Homebrew y Lima si faltan, crea la VM
    (8 GiB con 16 GB+, si no 4 GiB; 4 CPU; disco de 60 GiB), copia todo y corre `instalar-vm.sh`.
  - `instalar-vm.sh` (en la VM): apt (python3-venv, rclone…), recrea los 3 venvs con `pip install --no-deps -r` a partir
    de los `pip freeze` de `~/heatsignal/migracion-req/`, activa linger y habilita los mismos servicios y timers que en la PC.
    `heatsignal-tunnel` queda afuera porque era el túnel a la VM de GCP. Deja la marca `~/heatsignal/data/instalado`
    para no pisar una instalación con datos.
- Probado en la PC: el paquete tiene todas las bases sanas (quick_check ok) y los 3 venvs se instalan sin conflictos
  (Freqtrade 2026.9). Las dependencias tienen wheels para Linux ARM (aarch64). **`heatsignal-mac.sh` todavía no se corrió en una Mac real.**

## Trabajar desde la Mac

- Entrar a la VM con `limactl shell heatsignal`. Lo ideal es correr Claude Code **adentro de la VM**, en
  `~/criptoBoty/heatsignal`: ahí funcionan `systemctl --user` y `journalctl --user -u heatsignal-*`, y la memoria del
  proyecto ya viene restaurada. Desde la Mac, cada comando va con `limactl shell heatsignal -- <cmd>`.
- Arranque: la VM se registra con `limactl autostart enable heatsignal`. La Mac **no puede suspenderse**, porque en la PC
  las suspensiones de Windows cortaban los datos. Desactivar el reposo (Ajustes → Batería/Energía) y, si es notebook,
  dejarla enchufada.
- Git: el repo viene con `origin` = `git@github.com:nahuelbrizu/Heat-Signal-Boty.git`, rama `ingestion-binance-bybit`
  (la de trabajo; `master` está viejo). Para hacer pull o push desde la VM hace falta una clave SSH nueva o `gh auth login`;
  la de la PC no viajó.
- Si el paquete se armó antes del commit que agregó `deploy/mac/`, esos archivos están en la VM como *untracked* y
  `git pull` se niega a pisarlos. Si son idénticos a los del commit, borrarlos y hacer `git pull`.

## Revisar apenas quede instalado

1. `systemctl --user list-units 'heatsignal-*'`: corren ingestion, freqtrade, freqtrade-hyp y freqtrade-bybitdemo, y están los 13 timers.
2. `curl -s 127.0.0.1:18001/api/status`: los 4 exchanges `connected: true`.
3. Que la PC vieja esté **apagada** (`empaquetar.sh --frenar`). Si corren las dos, se duplica el gasto de LLM (el tope
   de US$5/semana se cuenta por equipo en `llm_spend.sqlite`) y las dos operan la misma demo de Bybit.
4. `rclone lsd gdrive:` funciona, porque los respaldos y exports van a Drive.
5. El panel anota un hueco entre el armado del paquete y el arranque en la Mac. Es esperable: el paperbot lo registra
   solo y no hay que rellenarlo a mano.

## Pendientes que vienen de la PC (no son de la migración)

- `heatsignal-macro` falla: falta `FRED_API_KEY` en `~/heatsignal/.env`, y la red de la PC no resolvía `gamma-api.polymarket.com`.
  En la Mac puede que el DNS sí resuelva.
- La ingesta avisa `tope de 300000 trade` en BTC y ETH: la ventana en memoria queda incompleta. Viene de antes y la VM tiene más RAM para subir el tope.
- `~/.bashrc` de la PC tenía alias `hs-*` que apuntaban al túnel o a GCP; no se migraron.
- Cuando la Mac ande, actualizar `estado.md` ("Dónde corre") y `conexion.md`.
