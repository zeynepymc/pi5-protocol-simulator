# pisim & TKN-Link v1.2 — Pi 5 + Gemini + ZeroMQ + MAVLink v2 + LoRa Simülasyonu

Raspberry Pi 5 görev bilgisayarı yazılımını, şifreli hava hattını ve YKİ alıcısını donanım olmadan sanal `socat` seri port üzerinden uçtan uca simüle eden proje.

- **TKN-Link v1.2 (`tkn/`):** `Gemini / yedek_veri → tkn-guard → ZeroMQ (tkn-bus XSUB/XPUB) → Zamanlayıcı + Kalıcı Defter → ChaCha20-Poly1305 MAVLink v2 → socat UART → YKİ Alıcısı (TUI)`
- **Temel Simülasyon (`gemsim/`):** `Gemini (sahte/gerçek) → denetim → ZeroMQ (HWM sınırlı) → MAVLink v2 → socat UART / LoRa → Alıcı (salt okunur TUI)`

---

## Linux ve Windows Farklılıkları (Özet)

Bu proje Raspberry Pi 5 / Ubuntu Linux hedefi için tasarlanmıştır ve çekirdek katmanında Linux'a özgü sistem özelliklerini kullanır.

| Özellik / Adım | Linux (Ubuntu / WSL 2) | Native Windows (PowerShell / CMD) |
| --- | --- | --- |
| **Uyumluluk** | Tam uyumlu (önerilen ortam) | Doğrudan çalışmaz; **WSL 2 (Ubuntu)** gerekir |
| **Sanal seri port** | `socat` PTY (`/tmp/tkn_tx <-> /tmp/tkn_rx`) otomatik kurulur | `socat` PTY desteklemez (`com0com` gibi harici sürücü gerekir) |
| **Kaynak limitleri (`gemsim/guard.py`)** | `resource` (`RLIMIT_AS`), `os.sched_setaffinity`, `/proc/self/status` | Python `resource` modülü Windows'ta yoktur (`ModuleNotFoundError`) |
| **ZeroMQ olay yolu (`config.toml`)** | `ipc:///tmp/tkn/...` Unix soketleri doğrudan çalışır | `ipc://` yerine `tcp://127.0.0.1:...` gerekir |
| **Kısayol aracı (`Makefile`)** | `make` yerleşik / `sudo apt install make` | Varsayılan olarak yüklü değildir |
| **Ortam aktivasyonu** | `source .venv/bin/activate` | `.venv\Scripts\Activate.ps1` |
| **Gizli API anahtarı (`GEMINI_API_KEY`)** | `read -s GEMINI_API_KEY && export GEMINI_API_KEY` | `$env:GEMINI_API_KEY = Read-Host -AsSecureString ...` (WSL önerilir) |

> **Windows kullanıcıları için:** Projeyi **WSL 2 (Ubuntu)** içinde çalıştırmanız gerekir. WSL 2, gerçek bir Linux çekirdeği sunduğu için `socat`, `ipc://`, `resource`, `make` ve tüm testler ek değişiklik olmadan Linux ile birebir aynı şekilde çalışır.

---

## Kurulum

### Seçenek A: Linux (Ubuntu / Debian)
```bash
# 1. Sistem araçları
sudo apt update && sudo apt install -y socat make

# 2. uv kurulu değilse
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.bashrc

# 3. Bağımlılıkları kur
make setup          # sadece sahte Gemini + testler
# veya gerçek Gemini API için:
make setup-gemini
```

### Seçenek B: Windows (WSL 2 — Ubuntu)
1. **PowerShell (Yönetici)** açıp WSL 2 + Ubuntu kurun (zaten kuruluysa 2. adıma geçin):
   ```powershell
   wsl --install -d Ubuntu
   ```
   *(Kurulum sonrası bilgisayarın yeniden başlatılması gerekebilir.)*

2. Başlat menüsünden **Ubuntu** terminalini açın ve projeyi Linux dosya sistemine (`~/`) alın (Windows `/mnt/c/...` yerine `~/` altında çalışmak çok daha hızlıdır ve Unix soket izinlerinde sorun çıkarmaz):
   ```bash
   sudo apt update && sudo apt install -y socat make git
   curl -LsSf https://astral.sh/uv/install.sh | sh
   source ~/.bashrc

   # Proje klasörüne geçin ve kurun:
   cd ~/pisim
   make setup-gemini
   ```

*(Not: Windows tarafında `uv` kurmak isterseniz `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"` komutu kullanılabilir; ancak tam simülasyon ve testler için WSL 2 içindeki Linux `uv` kurulumu kullanılmalıdır.)*

---

## Hızlı Çalıştırma (`Makefile` Kısayolları)

Kurulumdan sonra proje kök dizininde tek kelimelik komutlarla çalıştırabilirsiniz:

```bash
make              # tüm kısayolları listeler
make test         # hızlı kabul testleri (49 test)
make test-slow    # 1M iterasyonlu yavaş fuzz testi

# TKN-Link v1.2 simülasyonu (Ctrl+C ile durdurana kadar kesintisiz akar)
make tkn          # normal akış (sahte Gemini)
make tkn-target   # hedef tespiti (+10/+25 sn tekrarlar)
make tkn-multi    # çoklu hedef senaryosu
make tkn-offline  # çevrimdışı / yedek veri testi
make tkn-real     # gerçek Gemini API (GEMINI_API_KEY + GEMINI_MODEL gerekli)

# Temel gemsim simülasyonu (Ctrl+C ile durdurana kadar kesintisiz akar)
make sim          # normal akış (sahte Gemini)
make sim-target   # hedef tespiti
make sim-offline  # çevrimdışı / yedek veri testi
```

---

## Esnek Çalıştırma (CLI Komutları)

`pyproject.toml` içindeki `[project.scripts]` tanımları sayesinde özel parametrelerle de kısa şekilde çalıştırabilirsiniz:

```bash
# TKN-Link v1.2 (--forever veya --count 0 = Ctrl+C ile durdurana kadar sınırsız)
uv run tkn --scenario target --forever --speed 1
uv run tkn --scenario target --count 4 --speed 1
uv run tkn --fail offline --forever
uv run tkn-ctl status    # field profilinde arm / disarm / status

# Temel gemsim (--forever veya --count 0 = Ctrl+C ile durdurana kadar sınırsız)
uv run pisim --scenario normal --forever
uv run pisim --scenario out_of_range --mode inject --count 12
uv run pisim --line-fault all --count 12
```

Sanal ortamı bir kez aktif ederseniz (`source .venv/bin/activate`) başındaki `uv run` kısmını yazmadan doğrudan `tkn`, `tkn-ctl` ve `pisim` komutlarını kullanabilirsiniz.

---

## Gerçek Gemini API ile Çalıştırma

`GEMINI_API_KEY` asla koda, loga veya Git'e yazılmaz; yalnızca mevcut terminal oturumunda gizli olarak tanımlanır:

**Linux / WSL 2 (`bash`):**
```bash
read -s GEMINI_API_KEY && export GEMINI_API_KEY
export GEMINI_MODEL="gemini-2.5-flash"   # AI Studio model adınız

make tkn-real
# veya gerçek zamanlı (1x) canlı demo:
uv run tkn --real --scenario target --count 4 --speed 1
uv run pisim --real --scenario target --count 12 --speed 1
```

---

## Dosya Haritası

### `tkn/` — TKN-Link v1.2 (Faz 1)
- `config.toml`          radyo, zamanlayıcı, güvenlik ve soket ayarları
- `tkn/runner.py`        uçtan uca çok süreçli orkestratör (`uv run tkn`)
- `tkn/bus.py`           ZeroMQ `XSUB/XPUB` olay yolu (`tkn-bus`)
- `tkn/producer.py`      Gemini / yedek veri üreticisi
- `tkn/guard.py`         `D-01..D-11` telemetri doğrulama ve `AGL 120m` uyarısı
- `tkn/scheduler.py`     `P0/P1/P2` öncelikli zamanlayıcı ve `TxGate`
- `tkn/ledger.py`        saatlik `%1` (36 sn) kalıcı airtime defteri
- `tkn/crypto.py`        `ChaCha20-Poly1305` (16 B tag) ve `HKDF-SHA256` oturum anahtarı
- `tkn/uart.py`          4 kurallı `UartWriter` son savunma hattı ve `socat` köprüsü
- `tkn/yki.py`           YKİ alıcısı (`HUNT/HDR/BODY/RESYNC`, replay penceresi, TUI)
- `tkn/ctl.py`           `field` profili `arm/disarm/status` aracı (`uv run tkn-ctl`)

### `gemsim/` — Temel Simülasyon
- `gemsim/config.py`     tüm sayılar ve `TASLAK` radyo/paket bütçesi
- `gemsim/schema.py`     `TASLAK` kayıt ve MAVLink bit bayrak şeması
- `gemsim/mavlink/`      `UAV_SIM_TELEMETRY` (`msgid=50001`) MAVLink v2 XML tanımı
- `gemsim/mavlink_codec.py` MAVLink v2 paketleyici, akış ayrıştırıcı, yayın süresi hesabı
- `gemsim/zmq_bus.py`    Pi içi ZeroMQ hattı (HWM sınırlı, bayat kayıt eleme)
- `gemsim/lora_link.py`  `socat` sanal seri port, sanal E22 tampon/2.4 kbps taklidi, hat bozucu
- `gemsim/receiver.py`   MAVLink v2 alıcı denetimi, dönen log ve salt okunur canlı TUI
- `gemsim/pipeline.py`   4 süreçli Pi limitli orkestratör (`uv run pisim`)
- `gemsim/guard.py`      süreç içi RAM / CPU sınırı ve RSS ölçümü
- `gemsim/run_sim.py`    tek süreçli üretici + kuyruk + hız kilidi simülasyonu
