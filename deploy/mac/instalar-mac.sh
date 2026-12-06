#!/usr/bin/env bash
# Lo llama heatsignal-mac.sh en la Mac. Crea una VM Ubuntu 24.04 (Lima) con el usuario nahue e instala HeatSignal.
# Si falta Homebrew lo instala. Panel al terminar: http://127.0.0.1:18001
set -euo pipefail
cd "$(dirname "$0")"
VM=heatsignal
cargar_brew() { for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do if [ -x "$b" ]; then eval "$("$b" shellenv)"; fi; done; }
command -v brew >/dev/null || cargar_brew
if ! command -v brew >/dev/null; then
  echo "Instalando Homebrew (pide la clave de la Mac)..."
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  cargar_brew
fi
command -v limactl >/dev/null || brew install lima

echo "Verificando el paquete..."
shasum -a 256 -c heatsignal.tar.gz.sha256

if ! limactl list -q | grep -qx "$VM"; then
  GB=$(( $(sysctl -n hw.memsize) / 1073741824 ))
  if [ "$GB" -ge 16 ]; then MEM=8GiB; else MEM=4GiB; fi
  TMPD="$(mktemp -d)"
  cat > "$TMPD/$VM.yaml" <<YAML
minimumLimaVersion: 2.0.0
base:
- template:_images/ubuntu-24.04
cpus: 4
memory: $MEM
disk: 60GiB
mounts: []
containerd:
  system: false
  user: false
user:
  name: nahue
  home: /home/nahue
  uid: 1000
YAML
  limactl create --tty=false --name="$VM" "$TMPD/$VM.yaml"
fi
limactl start --tty=false "$VM"

echo "Copiando a la VM..."
limactl copy heatsignal.tar.gz instalar-vm.sh "$VM:/home/nahue/"
limactl shell --workdir /home/nahue "$VM" bash /home/nahue/instalar-vm.sh

limactl autostart enable "$VM" || limactl start-at-login "$VM" || echo "AVISO: no pude activar el arranque automatico de la VM"
open http://127.0.0.1:18001 || true
