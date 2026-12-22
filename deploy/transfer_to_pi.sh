#!/usr/bin/env bash
# Ubuntu gelistirme makinesinden Raspberry Pi 5'e temiz dosya aktarimi.
# Kullanim: ./deploy/transfer_to_pi.sh pi@raspberrypi.local [hedef_dizin]
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Kullanim: $0 <kullanici@pi-adresi> [hedef_dizin]" >&2
  echo "Ornek:    $0 pi@192.168.1.50 ~/tkn-link" >&2
  exit 1
fi

TARGET="$1"
DEST_DIR="${2:-~/tkn-link}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "Aktariliyor: ${SRC_DIR} -> ${TARGET}:${DEST_DIR}"
rsync -avz --delete \
  --exclude '.git' \
  --exclude '.venv' \
  --exclude '__pycache__' \
  --exclude '.pytest_cache' \
  --exclude 'sim_state' \
  --exclude '*.jsonl' \
  --exclude 'psk' \
  --exclude 'pisim' \
  --exclude 'pisim.pub' \
  "${SRC_DIR}/" "${TARGET}:${DEST_DIR}/"

echo ""
echo "Aktarim tamamlandi. Pi 5 uzerinde kurulum icin:"
echo "  ssh ${TARGET} 'cd ${DEST_DIR} && sudo ./deploy/install_pi5.sh'"
