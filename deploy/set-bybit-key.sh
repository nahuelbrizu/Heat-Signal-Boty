#!/usr/bin/env bash
# Carga la API key de Bybit DEMO sin que pase por ningun chat ni por el historial del shell.
#   ssh -t mac-emi '/usr/local/bin/limactl shell heatsignal -- bash ~/heatsignal/deploy/set-bybit-key.sh'
#
# Sirve para los dos tipos de key de Bybit:
#   HMAC (System-generated): se pegan key y secret.
#   RSA  (Self-generated):   se pega solo la key; el "secret" es la clave privada en PEM, que se lee del archivo
#                            y nunca se pega a mano. ccxt elige el algoritmo solo (bybit.py: si el secret
#                            contiene "PRIVATE KEY" firma con RSA PKCS#1 v1.5 + SHA-256 en base64).
#
# Antes de guardar nada: 1) la demo tiene que aceptar la key, 2) la cuenta REAL tiene que rechazarla (candado:
# este bot no opera con plata de verdad). Si algo falla no se toca el archivo y queda la key anterior.
set -euo pipefail
SECRETS="$HOME/heatsignal/freqtrade/config.bybitdemo.secrets.json"
CONFIG="$HOME/heatsignal/freqtrade/config.bybitdemo.json"
RSA_DIR="$HOME/.config/heatsignal/bybit-rsa"
SERVICIO=heatsignal-freqtrade-bybitdemo
# El firmado RSA necesita `cryptography`, que esta en el venv de Freqtrade, no en el python del sistema.
PY="$HOME/freqtrade/.venv/bin/python"

[[ -f "$SECRETS" ]] || { echo "No existe $SECRETS"; exit 1; }
[[ -x "$PY" ]] || { echo "No existe el python de Freqtrade en $PY"; exit 1; }
if ! grep -q '"demo_trading": *true' "$CONFIG"; then
  echo "CUIDADO: $CONFIG no tiene demo_trading=true. Este script es solo para la demo. No se cambio nada."
  exit 1
fi

read -rsp "Pega la API key de Bybit demo (no se muestra) y Enter: " KEY; echo
KEY="$(printf '%s' "$KEY" | tr -d '[:space:]')"
[[ -n "$KEY" ]] || { echo "Key vacia. No se cambio nada."; exit 1; }

PRIV="$RSA_DIR/demo.private.pem"
if [[ -f "$PRIV" ]]; then
  echo "Hay una clave privada RSA en $PRIV"
  read -rp "¿Usarla como secret? [S/n]: " USAR_RSA
else
  USAR_RSA=n
fi
if [[ "${USAR_RSA:-S}" =~ ^([Ss]|)$ && -f "$PRIV" ]]; then
  SECRET="$(cat "$PRIV")"
  echo "  Modo RSA: el secret sale de $PRIV (no se pega a mano)."
else
  read -rsp "Pega el API secret HMAC (no se muestra) y Enter: " SECRET; echo
  SECRET="$(printf '%s' "$SECRET" | tr -d '[:space:]')"
fi
[[ -n "$SECRET" ]] || { echo "Secret vacio. No se cambio nada."; exit 1; }

export KEY SECRET
probar() {  # $1 = host; imprime "retCode|retMsg"
  BYBIT_HOST="$1" "$PY" -c '
import base64, hashlib, hmac, json, os, time, urllib.error, urllib.request
k, s, host = os.environ["KEY"], os.environ["SECRET"], os.environ["BYBIT_HOST"]
# La hora la pone el servidor, no la VM: el reloj de la VM se atrasa cuando la Mac duerme o se satura (se vio
# 24 s de desfasaje) y Bybit rechaza todo lo que pase de recv_window. Es lo que hace ccxt con
# adjustForTimeDifference=true, que es por lo que el bot sigue andando igual.
try:
    with urllib.request.urlopen(f"https://{host}/v5/market/time", timeout=15) as r:
        ms = int(int(json.loads(r.read())["result"]["timeNano"]) / 1e6)
except Exception:
    ms = int(time.time() * 1000)
ts, recv, q = str(ms), "60000", "accountType=UNIFIED"
payload = (ts + k + recv + q).encode()
if "PRIVATE KEY" in s:   # mismo criterio que ccxt/bybit.py
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    priv = serialization.load_pem_private_key(s.encode(), None)
    sign = base64.b64encode(priv.sign(payload, padding.PKCS1v15(), hashes.SHA256())).decode()
else:
    sign = hmac.new(s.encode(), payload, hashlib.sha256).hexdigest()
req = urllib.request.Request(f"https://{host}/v5/account/wallet-balance?{q}", headers={
    "X-BAPI-API-KEY": k, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": recv, "X-BAPI-SIGN": sign})
try:
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.loads(r.read())
except urllib.error.HTTPError as e:
    d = {"retCode": e.code, "retMsg": e.read(200).decode("utf-8", "replace")}
except Exception as e:
    d = {"retCode": None, "retMsg": f"{type(e).__name__}: {e}"}
print(str(d.get("retCode")) + "|" + str(d.get("retMsg")))'
}

echo "Probando contra la demo (api-demo.bybit.com)..."
DEMO="$(probar api-demo.bybit.com)"
if [[ "${DEMO%%|*}" != "0" ]]; then
  echo "La key NO funciona en la demo: ${DEMO#*|}"
  echo "No se cambio nada."
  exit 1
fi
echo "  OK: la demo la acepta."

echo "Comprobando que la cuenta REAL la rechace..."
REAL="$(probar api.bybit.com)"
if [[ "${REAL%%|*}" == "0" ]]; then
  echo "PELIGRO: esta key TAMBIEN sirve en la cuenta real, asi que puede mover plata de verdad."
  echo "Este bot opera solo contra la demo. Borrala en Bybit y crea una dentro de Demo Trading."
  echo "No se cambio nada."
  exit 1
fi
echo "  OK: la real la rechaza (${REAL#*|})."

RESPALDO="$SECRETS.$(date +%Y%m%d-%H%M%S).bak"
cp -p "$SECRETS" "$RESPALDO"
umask 077
DEST="$SECRETS" "$PY" -c '
import json, os
p = os.environ["DEST"]
d = json.load(open(p))
d.setdefault("exchange", {})["key"] = os.environ["KEY"]
d["exchange"]["secret"] = os.environ["SECRET"]
tmp = p + ".tmp"
with open(tmp, "w") as f:
    json.dump(d, f, indent=2)
    f.write("\n")
os.replace(tmp, p)'
chmod 600 "$SECRETS"
unset KEY SECRET
echo "Guardada en $SECRETS (respaldo: $RESPALDO)."

systemctl --user restart "$SERVICIO"
sleep 10
ESTADO="$(systemctl --user is-active "$SERVICIO")"
echo "Servicio: $ESTADO"
if [[ "$ESTADO" != "active" ]]; then
  echo "Para volver atras:  cp -p '$RESPALDO' '$SECRETS' && systemctl --user restart $SERVICIO"
else
  echo "Mira el log unos minutos:  tail -f ~/heatsignal/freqtrade/user_data/logs/freqtrade-bybitdemo.log"
fi
