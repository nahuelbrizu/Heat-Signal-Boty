# Conexión: cómo entrar al panel, a FreqUI y a la VM

> Actualizado 2026-12-07 (Mac). Lo de GCP y la PC quedó como histórico más abajo. **Acá no van claves ni contraseñas.** Se consultan con los comandos de abajo.

## Ahora: Mac + VM Lima `heatsignal` (desde 2026-12-07)
Detalle de la migración en `migracion-mac.md`.

| Qué | Dónde |
|---|---|
| Panel | http://127.0.0.1:18001 (desde la Mac; Lima reenvía el puerto de la VM) |
| FreqUI Donchian | http://127.0.0.1:18081 |
| Freqtrade de hipótesis | http://127.0.0.1:18082 |
| Demo de Bybit | http://127.0.0.1:8083 |

- Sin túnel ni puertos públicos: todo escucha en `127.0.0.1` de la VM y Lima lo reenvía a `127.0.0.1` de la Mac.
- Entrar a la VM: `limactl shell heatsignal` (código en `~/criptoBoty/heatsignal`). Un comando suelto desde la Mac:
  `limactl shell heatsignal -- systemctl --user list-units 'heatsignal-*'`.
- Estado de la VM: `limactl list`. Arranca sola al iniciar sesión en la Mac; a mano: `limactl start heatsignal`.
- Logs: `journalctl --user -u heatsignal-<servicio> -n 50 --no-pager` (dentro de la VM).
- Git: `origin` por SSH con la clave `~/.ssh/id_ed25519` de la VM (`heatsignal-vm-mac`, cargada en GitHub).
- Secretos: `~/heatsignal/.env` (600) y `~/heatsignal/freqtrade/config*.secrets.json`, fuera de git. Para cargar una
  key sin pasarla por el chat, ver "Cargar o rotar una key" más abajo (en la VM `sudo systemctl` es
  `systemctl --user`).

## Histórico: GCP y PC (hasta 2026-12-04)

## Qué corre dónde
| Dónde | Qué | ¿Depende de la PC? |
|---|---|---|
| **VM** (GCP `instance-20261016-191100`, zona `asia-northeast1-a`, proyecto `vocal-operand-271906`, e2-medium 4 GB, disco 20 GB) | Ingesta, panel (:8000), grafo por sesiones, Freqtrade Donchian (:8081, FreqUI), Freqtrade de hipótesis (:8082, sin FreqUI) y los timers: bot de paper, puente, evaluación, macro, historia, archivado, respaldo y semanal | **No.** Son servicios de systemd y arrancan solos con la VM |
| **PC** (WSL Ubuntu) | Laboratorio (`~/heatsignal-lab`), timers del worker de pedidos y de `paper_compare`, y el **túnel** para mirar el panel | Sí |

Si la PC se apaga o se queda sin internet, **la VM sigue todo igual** y no se pierden datos. Lo único que se corta es
la vista del panel. Al volver, el túnel se reconecta solo.

## Acceso: túnel SSH permanente (sin puertos abiertos a internet)
El panel y FreqUI escuchan **solo en 127.0.0.1 de la VM**; no hay puertos expuestos. Se llega por un túnel SSH
desde la PC:

- Servicio de usuario en la PC: `~/.config/systemd/user/heatsignal-tunnel.service` (copia versionada en
  `deploy/pc/heatsignal-tunnel.service`).
  - Reenvía `localhost:18001` → panel (:8000 de la VM) y `localhost:18081` → FreqUI (:8081 de la VM). Desde 2026-10-27: Windows reserva el rango 7992–8991 (Hyper-V/WSL, cambia en cada arranque; ver `netsh int ipv4 show excludedportrange protocol=tcp`) y con WSL en modo mirrored (`C:\Users\nahue\.wslconfig`) el túnel no podía abrir 8000/8001/8081 ("Address already in use").
  - `ServerAliveInterval=30`: detecta un corte en ~90 s. `Restart=always` cada 10 s: se reconecta solo.
  - `ExitOnForwardFailure=yes`: si un puerto está ocupado, falla a la vista en vez de quedar a medias.
  - Habilitado (`default.target`) y con *linger* activo: arranca solo cuando arranca WSL, sin abrir sesión.
- **Windows no inicia WSL solo.** Hay que abrir una terminal de Ubuntu una vez después de prender la PC. Opcional:
  tarea de inicio de Windows con `wsl.exe -d Ubuntu --exec /bin/true` (pendiente si se quiere).

### Instalarlo en otra PC (o rehacerlo)
```bash
mkdir -p ~/.config/systemd/user
cp deploy/pc/heatsignal-tunnel.service ~/.config/systemd/user/   # ajustar la ruta de gcloud si no es /snap/bin/gcloud
systemctl --user daemon-reload
systemctl --user enable --now heatsignal-tunnel
loginctl enable-linger $USER
```
Requisito: `gcloud` instalado y logueado (`gcloud auth login`) con acceso al proyecto.

## Alias (`~/.bashrc` de la PC)
| Alias | Qué hace |
|---|---|
| `hs-open` | abre el panel → http://127.0.0.1:18001 |
| `hs-ft-open` | abre FreqUI → http://127.0.0.1:18081 |
| `hs-tunel` | estado del túnel + si responden el panel y FreqUI (código 200 = ok) |
| `hs-panel` / `hs-ft` | **reinician** el túnel permanente (ya no hace falta dejarlos abiertos en una terminal) |
| `hs-ft-pass` | muestra el usuario y la clave de FreqUI, leídos de la VM (`freqtrade/config.secrets.json`). **No pegarlos en el chat** |
| `hs-key` | carga la `ANTHROPIC_API_KEY` en la VM sin mostrarla |

## Puertos que "se cuelgan" (pasó el 22/10 y el 27/10: leer antes de tocar nada)
- Síntoma: el túnel reinicia en loop (`status=255`) o el navegador da `ERR_CONNECTION_REFUSED`. Error real (correr el
  `ExecStart` a mano): `bind [127.0.0.1]:8001: Address already in use` sin ningún proceso escuchando.
- Causa: Windows reserva rangos de puertos para Hyper-V/WSL en cada arranque (el 27/10: **7992–8991**, también
  4448–5854, 9081–9180, 13798–13897, 50000–50059). En modo mirrored WSL no puede usar esos puertos. Ver:
  `netsh.exe int ipv4 show excludedportrange protocol=tcp`. Por eso los puertos locales son 18001/18081 (fuera de todo).
- Si algún día 18001/18081 caen en un rango: elegir otros libres fuera de la lista y cambiarlos en
  `~/.config/systemd/user/heatsignal-tunnel.service`, `deploy/pc/heatsignal-tunnel.service`, los alias de `~/.bashrc` y
  este archivo; después `systemctl --user daemon-reload && hs-panel`.
- Usar **http://127.0.0.1:18001**, no `localhost`: `localhost` prueba primero IPv6 (`::1`), que en mirrored no llega a
  WSL, y tarda ~20 s en caer a IPv4 (parece colgado).
- WSL tiene que estar en mirrored: `C:\Users\nahue\.wslconfig` (`[wsl2]` / `networkingMode=mirrored`). El archivo viejo
  en `C:\Users\camtu\` no se lee (otro usuario de Windows). Verificar: `ip -4 addr` en WSL muestra la IP de la red de
  casa (192.168.x), no 172.x. Si muestra 172.x, `wsl --shutdown` en PowerShell y volver a abrir WSL.

## Si algo no anda
1. `hs-tunel`. Si dice `inactive` o los códigos no son 200, seguí con `hs-panel` (reinicia el túnel).
2. ¿Puerto ocupado? `ss -ltnp | grep -E ':18001|:18081'` y que no caigan en un rango reservado de Windows (`netsh.exe int ipv4 show excludedportrange protocol=tcp`). Si hay otro `ssh` viejo (un `gcloud compute ssh -L`
   abierto a mano), cerralo: el túnel permanente necesita los dos puertos libres.
3. Log del túnel: `journalctl --user -u heatsignal-tunnel -n 30 --no-pager`.
4. ¿La VM está prendida? `gcloud compute instances describe instance-20261016-191100 --zone asia-northeast1-a
   --project vocal-operand-271906 --format="value(status)"` → tiene que decir `RUNNING`.
5. Estado de los servicios en la VM:
   ```bash
   gcloud compute ssh --zone asia-northeast1-a --project vocal-operand-271906 instance-20261016-191100 \
     --command 'systemctl is-active heatsignal-ingestion heatsignal-freqtrade heatsignal-freqtrade-hyp; systemctl list-timers "heatsignal-*" --no-pager'
   ```

## Entrar a la VM (consola)
```bash
gcloud compute ssh --zone asia-northeast1-a --project vocal-operand-271906 instance-20261016-191100
```
- Código en `~/heatsignal` (sin git; se despliega con `git archive` + `gcloud compute scp`).
- Secretos en `~/heatsignal/.env` (permisos 600) y `~/heatsignal/freqtrade/config*.secrets.json`. Fuera de git.
- Bases en `~/heatsignal/data/`.

## Cargar o rotar una key sin pasarla por el chat
Dentro de la VM, por ejemplo para FRED:
```bash
cd ~/heatsignal && read -s -p "FRED key: " K && sed -i "/^FRED_API_KEY=/d" .env && echo "FRED_API_KEY=$K" >> .env && unset K && echo ok
sudo systemctl restart heatsignal-ingestion      # para que la tome el proceso principal
```
Igual para `GOOGLE_API_KEY` (Vertex, formato `AQ.`). Anthropic: `hs-key`.

## Seguridad
- Sin puertos públicos para el panel ni para FreqUI: todo va por SSH.
- Firewall de GCP: SSH (22) abierto. Pendientes:
  - borrar `default-allow-rdp`;
  - activar *deletion protection*;
  - más adelante, SSH solo por IAP.

  Ver `estado.md`.
- Keys que pasaron por el chat y conviene rotar: Anthropic, Gemini (AI Studio), Vertex (`AQ.`), FRED y la clave
  de FreqUI.
- Alternativas para entrar desde el celular u otra red sin abrir puertos (no implementadas): Tailscale (red
  privada) o IAP de Google. Decidirlo antes de exponer cualquier cosa.
