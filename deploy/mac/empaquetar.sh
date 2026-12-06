#!/usr/bin/env bash
# Corre en la PC actual. Arma UN archivo (heatsignal-mac.sh) que se copia a la Mac y se corre ahi.
#   bash empaquetar.sh [carpeta]   arma el archivo sin frenar nada (def: ~/heatsignal-migracion)
#   bash empaquetar.sh --frenar    apaga HeatSignal en esta PC (antes de instalar en la Mac)
#   bash empaquetar.sh --reactivar lo vuelve a prender en esta PC (no usar si la Mac ya esta corriendo)
# OJO: el archivo lleva las claves (.env, Bybit demo, Drive). Pasarlo por USB o red local y borrarlo despues.
set -euo pipefail
AQUI="$(cd "$(dirname "$0")" && pwd)"
SERVICIOS="heatsignal-ingestion.service heatsignal-freqtrade.service heatsignal-freqtrade-hyp.service heatsignal-freqtrade-bybitdemo.service"
TIMERS="$(cd ~/.config/systemd/user && ls heatsignal-*.timer)"

case "${1:-}" in
  --reactivar) systemctl --user enable --now $SERVICIOS $TIMERS; echo "HeatSignal prendido en esta PC"; exit 0 ;;
  --frenar)
    systemctl --user disable --now $TIMERS
    systemctl --user disable --now $SERVICIOS
    systemctl --user stop 'heatsignal-*.service'
    echo "HeatSignal apagado en esta PC"; exit 0 ;;
  -*) echo "opcion desconocida: $1" >&2; exit 1 ;;
esac
DEST="${1:-$HOME/heatsignal-migracion}"
umask 077
mkdir -p "$DEST"
TMP="$(mktemp -d "$DEST/.tmp.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

REQ="$HOME/heatsignal/migracion-req"
mkdir -p "$REQ"
"$HOME/heatsignal/backend/.venv/bin/python" -m pip freeze > "$REQ/backend.txt"
"$HOME/freqtrade/.venv/bin/python" -m pip freeze > "$REQ/freqtrade.txt"
"$HOME/heatsignal-lab/ft/.venv/bin/python" -m pip freeze > "$REQ/lab-ft.txt"

echo "Copiando las bases (copia consistente, sin frenar)..."
mkdir -p "$TMP/copia/heatsignal/data" "$TMP/copia/heatsignal-lab"
python3 - "$TMP/copia" <<'PY'
import pathlib, sqlite3, sys
home, out = pathlib.Path.home(), pathlib.Path(sys.argv[1])
for d in ("heatsignal/data", "heatsignal-lab"):
    for f in sorted((home / d).glob("*.sqlite")):
        src = sqlite3.connect(f"file:{f}?mode=ro", uri=True, timeout=60)
        dst = sqlite3.connect(out / d / f.name)
        src.backup(dst)
        ok = dst.execute("pragma quick_check").fetchone()[0]
        dst.close(); src.close()
        if ok != "ok":
            sys.exit(f"{f.name}: {ok}")
PY

echo "Empaquetando (unos minutos)..."
cd "$HOME"
RC=0
# Las bases vivas se excluyen; entran las copias (copia/... -> su ruta real). tar 1 = un log cambio mientras se leia.
tar -I 'gzip -1' -cf "$TMP/heatsignal.tar.gz" \
  --transform 's,^copia/,,' \
  --exclude='.venv' --exclude='__pycache__' --exclude='.pytest_cache' --exclude='heatsignal/restore-*' \
  --exclude='heatsignal/data/*.sqlite-*' --exclude='heatsignal-lab/*.sqlite-*' \
  --anchored --exclude-from=<(ls -d heatsignal/data/*.sqlite heatsignal-lab/*.sqlite) \
  criptoBoty/heatsignal heatsignal heatsignal-lab \
  .config/rclone/rclone.conf .claude/projects/-home-nahue-criptoBoty \
  $(ls .config/systemd/user/heatsignal-*.service .config/systemd/user/heatsignal-*.timer) \
  -C "$TMP" copia/heatsignal copia/heatsignal-lab || RC=$?
[ "$RC" -le 1 ] || { echo "fallo el empaquetado (tar $RC)" >&2; exit 1; }

# Control: todas las bases copiadas tienen que estar en el paquete
tar -tzf "$TMP/heatsignal.tar.gz" > "$TMP/lista"
(cd "$TMP/copia" && find heatsignal heatsignal-lab -name '*.sqlite') | while read -r f; do
  grep -qxF "$f" "$TMP/lista" || { echo "falta $f en el paquete" >&2; exit 1; }
done

cp "$AQUI/instalar-mac.sh" "$AQUI/instalar-vm.sh" "$TMP/"
(cd "$TMP" && sha256sum heatsignal.tar.gz > heatsignal.tar.gz.sha256)
# Archivo unico: encabezado (abrir.sh) + tar con todo, pegado atras. El encabezado sabe en que byte empieza el tar.
N=$(( $(wc -c < "$AQUI/abrir.sh") + 1 ))
sed "s/^INICIO=0000000000$/INICIO=$(printf %010d "$N")/" "$AQUI/abrir.sh" > "$TMP/salida"
tar -cf - -C "$TMP" instalar-mac.sh instalar-vm.sh heatsignal.tar.gz.sha256 heatsignal.tar.gz >> "$TMP/salida"
mv "$TMP/salida" "$DEST/heatsignal-mac.sh"
ls -lh "$DEST/heatsignal-mac.sh"
