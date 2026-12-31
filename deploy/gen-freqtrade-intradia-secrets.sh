#!/usr/bin/env bash
# Genera freqtrade/config.bybit<tf>.secrets.json en la VM: la API REST de los bots intradia de Bybit
# (donchian-intradia-30m-v1 y -1h-v1), SOLO en 127.0.0.1.
#   bash ~/heatsignal/deploy/gen-freqtrade-intradia-secrets.sh          (las dos temporalidades)
#   bash ~/heatsignal/deploy/gen-freqtrade-intradia-secrets.sh 30m      (una sola)
#
# - NO lleva claves de Bybit: estos bots corren en dry-run (precios reales, llenado simulado) y solo leen datos
#   publicos. Lo unico que hay aca adentro es el usuario y la clave de FreqUI.
#   Por que dry-run: la cuenta demo de Bybit tiene UNA posicion por simbolo, asi que con ordenes reales estos
#   bots y el de 4h se pisarian el TP/SL (ver el $comment de config.bybit30m.json).
# - Usuario, clave, jwt_secret_key y ws_token aleatorios (modulo secrets de Python); permisos 600.
# - No imprime ningun secreto. Si el archivo ya existe no lo toca (borrarlo a mano para regenerar y reiniciar
#   el servicio).
# - Ver la clave (para FreqUI por tunel):
#   python3 -c 'import json;print(json.load(open("/home/nahue/heatsignal/freqtrade/config.bybit30m.secrets.json"))["api_server"]["password"])'
set -euo pipefail

# temporalidad -> puerto. Tiene que coincidir con RunConfig.ft_intradia_ports (backend/.../ingestion/run.py),
# que es de donde el panel saca la URL de cada bot. 8083 lo ocupa el de 4h.
declare -A PUERTO=( [30m]=8085 [1h]=8086 )

TFS=("$@")
if [[ ${#TFS[@]} -eq 0 ]]; then TFS=(30m 1h); fi

for TF in "${TFS[@]}"; do
  PORT="${PUERTO[$TF]:-}"
  if [[ -z "$PORT" ]]; then
    echo "Temporalidad desconocida: $TF (hay: ${!PUERTO[*]})" >&2
    exit 2
  fi
  OUT="$HOME/heatsignal/freqtrade/config.bybit$TF.secrets.json"
  if [[ -e "$OUT" ]]; then
    echo "Ya existe $OUT: no se cambio nada."
    continue
  fi
  umask 077
  python3 - "$OUT" "$PORT" "$TF" <<'EOF'
import json, secrets, sys
out, port, tf = sys.argv[1], int(sys.argv[2]), sys.argv[3]
cfg = {"api_server": {
    "enabled": True,
    "listen_ip_address": "127.0.0.1",   # nunca 0.0.0.0: sin puerto abierto en el firewall
    "listen_port": port,
    "verbosity": "error",
    "enable_openapi": False,
    "jwt_secret_key": secrets.token_hex(32),
    "ws_token": secrets.token_urlsafe(24),
    "CORS_origins": [],
    "username": f"hs-{tf}-" + secrets.token_hex(3),
    "password": secrets.token_urlsafe(24),
}}
with open(out, "x", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
EOF
  chmod 600 "$OUT"
  echo "Listo: $OUT (permisos 600, API en 127.0.0.1:$PORT). No se imprimio ningun secreto."
done
