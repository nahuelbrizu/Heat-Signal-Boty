#!/usr/bin/env bash
# HeatSignal para Mac: este archivo trae todo adentro. En la Mac:  bash heatsignal-mac.sh
set -euo pipefail
INICIO=0000000000
[ "$(uname)" = Darwin ] || { echo "Esto se corre en la Mac" >&2; exit 1; }
echo "Antes de seguir, HeatSignal tiene que estar APAGADO en la PC vieja:"
echo "  bash ~/criptoBoty/heatsignal/deploy/mac/empaquetar.sh --frenar"
echo "(si corren las dos, se duplica el gasto de LLM y operan la misma demo de Bybit)"
printf "Ya esta apagado? (s/n) "
read -r R
case "$R" in s|S|si|SI|Si) ;; *) echo "Cancelado, no se instalo nada."; exit 1 ;; esac
TMPD="$(mktemp -d)"
trap 'rm -rf "$TMPD"' EXIT
echo "Abriendo el paquete..."
tail -c "+$((10#$INICIO))" "$0" | tar -xf - -C "$TMPD"
bash "$TMPD/instalar-mac.sh"
echo "Listo. Panel: http://127.0.0.1:18001 . Ya podes borrar este archivo (lleva tus claves)."
exit 0
