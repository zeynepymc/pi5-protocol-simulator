# pisim: Pi 5 + Gemini + ZeroMQ + MAVLink v2 + LoRa simülasyonu

Uçtan uca mimari (Ubuntu'da sanal `socat` seri port ile, Pi 5 sınırları içinde):
`Gemini (sahte/gerçek) → denetim → ZeroMQ (HWM sınırlı) → MAVLink v2 → socat UART / LoRa → Alıcı (salt okunur TUI)`

## Kurulum
```bash
sudo apt install socat
uv sync --extra dev
# gerçek Gemini için:
uv sync --extra dev --extra gemini
```

## Testler (tek komutla tüm senaryo kataloğu)
```bash
uv run pytest -q
```

## Tam uçtan uca simülasyon (ZeroMQ + MAVLink v2 + socat + Canlı TUI)
```bash
# Sahte Gemini (kota harcamaz):
uv run python -m gemsim.pipeline --scenario normal --count 12
uv run python -m gemsim.pipeline --scenario target --count 12
uv run python -m gemsim.pipeline --fail offline --count 12
uv run python -m gemsim.pipeline --scenario out_of_range --mode inject --count 12
uv run python -m gemsim.pipeline --line-fault all --count 12

# Gerçek Gemini (anahtar asla koda/sohbete yazılmaz):
read -s GEMINI_API_KEY && export GEMINI_API_KEY
export GEMINI_MODEL=<AI_Studio_model_adi>
uv run python -m gemsim.pipeline --real --scenario normal --count 12
uv run python -m gemsim.pipeline --real --scenario target --count 12
# Gerçek zamanlı (22 sn aralıklı) canlı demo için:
uv run python -m gemsim.pipeline --real --scenario target --count 12 --speed 1
```

## Dosya haritası
- `gemsim/config.py`         tüm sayılar ve `TASLAK` radyo/paket bütçesi
- `gemsim/schema.py`         `TASLAK` kayıt ve MAVLink bit bayrak şeması
- `gemsim/mavlink/pisim.xml` `UAV_SIM_TELEMETRY` (msgid=50001) MAVLink v2 XML tanımı
- `gemsim/mavlink_codec.py`  MAVLink v2 paketleyici, akış ayrıştırıcı, yayın süresi hesabı
- `gemsim/zmq_bus.py`        Pi içi ZeroMQ hattı (HWM sınırlı, bayat kayıt eleme)
- `gemsim/lora_link.py`      `socat` sanal seri port, sanal E22 tampon/2.4 kbps taklidi, hat bozucu
- `gemsim/receiver.py`       MAVLink v2 alıcı denetimi, dönen log ve salt okunur canlı terminal arayüzü
- `gemsim/pipeline.py`       4 süreçli (`Producer`, `Packetizer`, `Sender`, `Receiver`) Pi limitli orkestratör
- `gemsim/guard.py`          süreç içi 1 GB RAM / 2 CPU sınırı ve RSS ölçümü
- `gemsim/run_sim.py`        yalnızca üretici + kuyruk + hız kilidi tek süreç simülasyonu
# pi5-protocol-simulator
