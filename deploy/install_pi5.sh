#!/usr/bin/env bash
# Raspberry Pi 5 (64-bit Raspberry Pi OS / Ubuntu) tek komutluk TKN-Link v1.4 kurulum betigi.
# Kullanim (Pi 5 uzerinde): sudo ./deploy/install_pi5.sh
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "HATA: Bu betik root (sudo) ile calistirilmalidir." >&2
  exit 1
fi

ARCH="$(uname -m)"
echo "[1/7] Sistem kontrolu: $(uname -s) ${ARCH}"
if [[ "${ARCH}" != "aarch64" && "${ARCH}" != "arm64" ]]; then
  echo "UYARI: Hedef ARM64 (Raspberry Pi 5) degil (${ARCH}); kurulum devam ediyor."
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="/opt/tkn-link"

echo "[2/7] Sistem kullanicisi (tkn) ve dialout grubu hazirlaniyor..."
if ! id -u tkn >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin --groups dialout tkn
else
  usermod -aG dialout tkn
fi

echo "[3/7] Uygulama dosyalari ${APP_DIR} dizinine kopyalaniyor..."
mkdir -p "${APP_DIR}"
rsync -a --delete \
  --exclude '.git' --exclude '.venv' --exclude '__pycache__' \
  --exclude '.pytest_cache' --exclude 'sim_state' --exclude '*.jsonl' --exclude 'psk' \
  "${SRC_DIR}/" "${APP_DIR}/"
chown -R tkn:tkn "${APP_DIR}"

echo "[4/7] uv ve Python bagimliliklari kuruluyor (yalnizca calisma zamani, --no-dev)..."
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
fi
su -s /bin/bash tkn -c "cd ${APP_DIR} && uv sync --frozen --no-dev"

echo "[5/7] /etc/tkn ve /var/lib/tkn dizinleri + PSK hazirlaniyor..."
install -d -o tkn -g tkn -m 0700 /etc/tkn /var/lib/tkn /var/lib/tkn/logs
if [[ ! -f /etc/tkn/config.toml ]]; then
  install -o tkn -g tkn -m 0600 "${APP_DIR}/config.pi5.toml" /etc/tkn/config.toml
  echo "  -> /etc/tkn/config.toml olusturuldu (UART portlarini kontrol edin)."
else
  echo "  -> /etc/tkn/config.toml zaten var, korunuyor."
fi
if [[ ! -f /etc/tkn/psk ]]; then
  head -c 32 /dev/urandom > /etc/tkn/psk
  chown tkn:tkn /etc/tkn/psk
  chmod 0600 /etc/tkn/psk
  echo "  -> Yeni 32 B PSK olusturuldu: /etc/tkn/psk (YKI PC'ye guvenli kopyalayin!)"
fi

echo "[6/7] systemd servisi kuruluyor ve etkinlestiriliyor..."
install -m 0644 "${APP_DIR}/deploy/tkn-uav.service" /etc/systemd/system/tkn-uav.service
systemctl daemon-reload
systemctl enable tkn-uav.service

echo "[7/7] UART donanim kontrolu:"
for dev in /dev/ttyAMA0 /dev/ttyAMA1; do
  if [[ -e "${dev}" ]]; then
    echo "  [OK] ${dev} mevcut"
  else
    echo "  [UYARI] ${dev} bulunamadi! /boot/firmware/config.txt icinde dtparam=uart0=on / dtoverlay=uart1-pi5 kontrol edin."
  fi
done

cat <<'EOF'

Kurulum tamamlandi! Sonraki adimlar:
  1. Servisi baslat:     sudo systemctl start tkn-uav
  2. Durum & RAM gor:    sudo -u tkn /opt/tkn-link/.venv/bin/tkn-ctl status --config /etc/tkn/config.toml
  3. Yayini ac (ARM):    sudo -u tkn /opt/tkn-link/.venv/bin/tkn-ctl arm --config /etc/tkn/config.toml
  4. Loglari izle:       journalctl -u tkn-uav -f
  5. PSK'yi YKI'ye al:   scp pi@<pi-ip>:/etc/tkn/psk ~/tkn_yki_state/psk   (asla git/loga yazma!)
EOF
