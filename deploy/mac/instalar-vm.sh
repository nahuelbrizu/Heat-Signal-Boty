#!/usr/bin/env bash
# Lo llama instalar-mac.sh adentro de la VM Ubuntu. Deja HeatSignal corriendo igual que en la PC.
set -euo pipefail
[ "$HOME" = /home/nahue ] || { echo "el HOME tiene que ser /home/nahue (es $HOME)" >&2; exit 1; }
cd "$HOME"
if [ -e heatsignal/data/instalado ]; then
  echo "Ya hay una instalacion con datos en esta VM: no la piso (borrar heatsignal/data/instalado para forzar)" >&2
  exit 1
fi
sudo apt-get update -q
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-venv python3-dev build-essential git rclone curl

echo "Descomprimiendo..."
tar -xzf heatsignal.tar.gz

REQ="$HOME/heatsignal/migracion-req"
entorno() {  # carpeta del venv, requirements
  python3 -m venv "$1"
  "$1/bin/pip" install -q --upgrade pip
  "$1/bin/pip" install -q --no-deps -r "$2"
}
echo "Instalando entornos de Python (varios minutos)..."
entorno "$HOME/criptoBoty/heatsignal/backend/.venv" "$REQ/backend.txt"
mkdir -p "$HOME/freqtrade"
entorno "$HOME/freqtrade/.venv" "$REQ/freqtrade.txt"
entorno "$HOME/heatsignal-lab/ft/.venv" "$REQ/lab-ft.txt"

sudo loginctl enable-linger "$USER"
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
systemctl --user daemon-reload
# heatsignal-tunnel queda afuera: era el tunel a la VM vieja de GCP
systemctl --user enable --now heatsignal-ingestion.service heatsignal-freqtrade.service \
  heatsignal-freqtrade-hyp.service heatsignal-freqtrade-bybitdemo.service \
  $(cd "$HOME/.config/systemd/user" && ls heatsignal-*.timer)
touch heatsignal/data/instalado
rm -f heatsignal.tar.gz

echo "Esperando el panel..."
for i in $(seq 1 40); do
  if curl -s -m 5 -o /dev/null http://127.0.0.1:18001/api/status; then
    echo "OK: panel respondiendo"; systemctl --user --no-pager list-units 'heatsignal-*.service' --state=running; exit 0
  fi
  sleep 3
done
echo "El panel no respondio: journalctl --user -u heatsignal-ingestion -n 50" >&2
exit 1
