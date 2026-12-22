# `pisim` — Pi 5 + Gemini + ZeroMQ + MAVLink v2 + LoRa Simülasyon Sistemi ve Sonuç Raporu

**Tarih:** 12 Aralık 2026  
**Çalışma Ortamı:** Ubuntu Linux, Python 3.14.4 (`pyproject.toml` gereksinimi `>=3.11`), paket yöneticisi `uv`, sanal seri port `socat`

---

## 1. Sistemin Amacı ve Genel Mimarisi

Bu sistem, Raspberry Pi 5 üzerinde canlı sentetik İHA telemetri verisinin alınıp denetlenmesini, Pi içi kuyruklardan geçirilip kompakt **MAVLink v2** paketlerine dönüştürülmesini, **LoRa** radyo sınırları (paket bütçesi, %1 görev çevrimi, 2,4 kbps hava hızı, sert gönderim kilidi) içinde sanal seri porttan iletilmesini ve alıcıdaki **salt okunur** canlı arayüzde denetlenmesini uçtan uca simüle eder.

```mermaid
flowchart LR
    G["Gemini API (gercek/sahte)"] --> P["Producer Sureci\n(denetim + 100 kayit kuyruk + yedek)"]
    P -->|"ZeroMQ PUSH/PULL\n(HWM=20)"| PK["Packetizer Sureci\n(bayat eleme + seq + MAVLink v2)"]
    PK -->|"ZeroMQ PUSH/PULL\n(HWM=20)"| S["Sender Sureci\n(20 sn kilit + 60 B kilit + 2.4 kbps)"]
    S -->|"pyserial + socat PTY"| B["Hat Bozucu Kopru\n(opsiyonel: drop/dup/reorder/corrupt/split)"]
    B -->|"pyserial + socat PTY"| R["Receiver Sureci\n(MAVLink akis + sira/CRC denetimi + donen log)"]
    R --> TUI["Salt Okunur Canli TUI\n(+ surec basi RSS/CPU izleme)"]
```

### Süreç Mimarisi (`gemsim/pipeline.py`)
Orkestratör (`run_pipeline`), `multiprocessing.get_context("spawn")` ile **4 ayrı işletim sistemi süreci** başlatır:
1. **`producer`** (`_producer_proc`): Gemini'den (`RealGemini` veya `FakeGemini`) toplu kayıt alır, Pydantic şeması ve zaman/aralık kurallarıyla denetler, sınırlı kuyrukta (`queue_max=100`) tutar. Hata veya geçersiz toplu yanıt durumunda `make_fallback` (`backup=True`) dairesel yedek rotaya geçer. Çoklu toplu isteklerde kayıtların `ts_future_horizon_s` (300 sn) sınırına takılmaması için ilk 2 kayıttan sonra gönderim hızına (`interval_s=22.0` sn) uyumlu çıkış yapar.
2. **`packetizer`** (`_packetizer_proc`): ZeroMQ `PULL` üzerinden kayıtları alır, kuyrukta beklerken bayatlayanları (`now - ts > 120.0` sn) atar, normal modda fiziksel sınırları tekrar doğrular, artan Pi sıra numarası (`seq`) atar ve `MavlinkEncoder` ile MAVLink v2 çerçevesine çevirir.
3. **`sender`** (`_sender_proc`): ZeroMQ `PULL` üzerinden çerçeveleri alır, `VirtualLoRaSender` ile 20 sn sert gönderim aralığı kilidini, 60 bayt paket boyutu kilidini, 512 bayt sanal E22 modül tamponunu ve 2,4 kbps seri yazım hızını uygular; veriyi `socat` sanal seri portuna (`port_tx`) yazar.
4. **`receiver`** (`_receiver_proc`): Alıcı `socat` seri portundan (`port_rx`) bayt akışını okur, `MavlinkDecoder` ile birleştirir, `TelemetryAnalyzer` ile sıra/CRC/zaman/değer ihlallerini denetler, boyut sınırlı JSONL loga yazar ve canlı TUI'yi besler.

---

## 2. ZeroMQ + MAVLink v2 Hibrit Protokol ve Paket Bütçesi

### İç Katman: ZeroMQ (`gemsim/zmq_bus.py`)
- Süreçler arası iletişimde `ipc://` tabanlı `PUSH`/`PULL` soketleri kullanılır.
- Her sokette `SNDHWM = 20` ve `RCVHWM = 20` (`LINGER = 200 ms`) ayarlıdır.
- `send_record_noblock` ve `send_frame_noblock` çağrıları `zmq.NOBLOCK` ile çalışır; aşağı yön yavaşladığında RAM şişmez (`zmq_hwm_waits` geri basıncı uygulanır).
- `Packetizer → Sender` arasında iki parçalı ZeroMQ mesajı (`[json_meta, mavlink_frame_bytes]`) taşınır.

### RF Katmanı: MAVLink v2 (`gemsim/mavlink/pisim.xml`, `gemsim/mavlink_codec.py`)
`pymavlink.generator.mavgen` (v2.0) ile üretilen özel **`UAV_SIM_TELEMETRY` (`msgid=50001`, TASLAK)** mesajı, ondalıklı sayılar yerine ölçeklenmiş tam sayılar kullanır:

| Alan | Tip | Boyut | Açıklama |
| --- | --- | --- | --- |
| `ts_ms` | `uint64_t` | 8 B | Epoch milisaniye (`ts * 1000`) |
| `seq` | `uint32_t` | 4 B | Pi tarafından atanan artan sıra numarası |
| `lat_e7` | `int32_t` | 4 B | Enlem (`lat * 1e7`) |
| `lon_e7` | `int32_t` | 4 B | Boylam (`lon * 1e7`) |
| `alt_cm` | `int32_t` | 4 B | İrtifa santimetre (`alt_m * 100`) |
| `speed_cms` | `uint16_t` | 2 B | Hız cm/s (`speed_ms * 100`) |
| `flags` | `uint8_t` | 1 B | Bit maskesi: `1=target`, `2=backup`, `4=fault_injected` |
| **Toplam Payload** | — | **27 B** | + 10 B MAVLink v2 başlık (`0xFD`) + 2 B X.25 CRC = **39 B** (`flags=0` iken MAVLink v2 zero-trimming ile **38 B**) |

### Radyo Bütçesi ve %1 Görev Çevrimi Hesabı (`TASLAK`)
`gemsim/config.py` içinde tanımlı **E22-900T22S** varsayımı değerleri:
- Hava hızı: `2400 bps` (`300 B/s`)
- Hedef paket bütçesi: `max_packet_bytes = 60 B` (donanım üst sınırı `module_max_packet_bytes = 240 B`)
- Gözlemlenen paket boyutu: **38–39 bayt** (`<= 60 B` bütçe içinde)
- Ham yayın süresi (`airtime_s`): `39 * 8 / 2400 = 0.13 sn` (`38 B` için `0.1267 sn`)
- %1 görev çevrimi için gereken en kısa aralık: `0.13 / 0.01 = 13.0 sn` (`38 B` için `12.67 sn`)
- Tanımlı sert gönderim kilidi (`min_interval_s = 20.0 sn`) ve hedef aralık (`interval_s = 22.0 sn`), %1 görev çevrimi sınırını rahatlıkla sağlamaktadır.

---

## 3. Uygulanan Sert Kurallar, Güvenlik ve Dayanıklılık

1. **Gönderim ve Boyut Kilitleri:**
   - `RateLock` (`gemsim/ratelock.py`) ve `VirtualLoRaSender` (`gemsim/lora_link.py`), `min_interval_s = 20.0 sn` dolmadan paket çıkışını engeller.
   - `MavlinkEncoder` ve `VirtualLoRaSender`, `min(60 B, 240 B)` boyut sınırını aşan paketleri reddeder (`PacketTooLarge` / `size_locked`).
   - `mode="normal"` içinde doğrulamadan geçmeyen kayıt ne ZeroMQ'ya ne seri porta gönderilir.
2. **Zaman Damgası ve Üretici İyileştirmeleri (`gemsim/producer.py`):**
   - Ardışık toplu isteklerde kuyrukta bekleyen son kaydın zamanıyla çakışmayı önlemek için `_next_start()` (`max(now, _last_ts + interval_s)`) eklendi; `dropped:ts_not_increasing` hatası tamamen giderildi.
3. **Gerçek Gemini İyileştirmeleri (`gemsim/real_gemini.py`):**
   - `SCENARIO_TEXT` ile `"target"` senaryosunda ilk 3 kayıtta `target=false`, sonraki 3 ardışık kayıtta `target=true`, kalanlarda `target=false` talimatı eklendi.
   - API hatalarında `GEMINI_API_KEY` değerini `***` ile maskeleyip ilk 300 karakteri `stderr`'e ve `last_error` alanına yazan günlükleme eklendi (`429` ayrımı dahil).
   - Anahtar kodda, logda veya yapılandırmada tutulmaz; yalnızca ortam değişkeninden (`GEMINI_API_KEY`, `GEMINI_MODEL`) okunur.
4. **Pi 5 Donanım Sınırları Garantisi (`gemsim/guard.py`, `gemsim/pipeline.py`):**
   - 4 sürecin her biri açılışta `apply_limits(mem_mb=1024, cpus=2)` çalıştırır (`resource.RLIMIT_AS = 1024 MB`, `os.sched_setaffinity` ile 2 CPU çekirdeği).
   - Her süreç `/proc/self/status` (`VmRSS`) ve `ru_maxrss` üzerinden kendi anlık ve tepe RAM değerini raporlar.
   - Alıcı logları `RotatingFileHandler` ile `2 MB x 3 yedek` olarak sınırlanır (SD kart koruması).
   - Bir alt süreç beklenmedik şekilde kapanırsa koordinatör `max_restarts=2` sınırına kadar otomatik yeniden başlatır.
5. **Salt Okunur Demo Arayüzü (`gemsim/receiver.py`):**
   - `TerminalDashboard`, alıcı verisini yalnızca gösterir; İHA'ya veya seri porta hiçbir kontrol komutu göndermez.

---

## 4. Dosya Haritası

| Dosya | Rol |
| --- | --- |
| `gemsim/config.py` | Tüm sayılar ve `TASLAK` radyo/kuyruk/ZeroMQ/Pi ayarları |
| `gemsim/schema.py` | Pydantic kayıt şeması ve MAVLink bit bayrakları |
| `gemsim/clock.py` | `SimClock` (tek süreç) ve `ScaledClock` (çoklu süreç senkron saat) |
| `gemsim/producer.py` | Toplu API çağrısı, `_next_start`, doğrulama, sınırlı kuyruk, yedek geçişi |
| `gemsim/validator.py` | JSON ayrıştırma, aralık, eski (`stale`) ve ileri zaman (`future_ts`) denetimi |
| `gemsim/fallback.py` | Deterministik dairesel yedek rota (`backup=True`) |
| `gemsim/real_gemini.py` | `google-genai` istemcisi, senaryo metni, anahtar maskeli hata günlüğü |
| `gemsim/fake_gemini.py` | Kota harcamayan sahte API (`normal`, `target`, `stale`, `out_of_range`, `missing_field`, `bad_json`, `timeout`/`rate_limit`/`offline`/`flaky`) |
| `gemsim/mavlink/pisim.xml`, `dialect.py` | `UAV_SIM_TELEMETRY` (ID `50001`) MAVLink v2 XML ve `mavgen` üretimi kod |
| `gemsim/mavlink_codec.py` | MAVLink v2 kodlayıcı/çözücü, boyut kilidi ve yayın süresi hesabı |
| `gemsim/zmq_bus.py` | ZeroMQ `PUSH/PULL` yardımcıları ve `packetize_record` |
| `gemsim/lora_link.py` | `SocatLink`, `VirtualLoRaSender`, `LineFaultInjector`, `FaultyWireBridge` |
| `gemsim/receiver.py` | `TelemetryAnalyzer`, dönen JSONL loglayıcı ve `TerminalDashboard` |
| `gemsim/pipeline.py` | 4 süreçli tam uçtan uca simülasyon orkestratörü |
| `gemsim/guard.py` | `apply_limits`, `current_rss_mb`, `peak_rss_mb` |
| `gemsim/ratelock.py` | Sert aralık kilidi (`RateLock`) |
| `gemsim/run_sim.py` | İlk aşama tek süreçli simülasyon giriş noktası |
| `CLAUDE.md`, `README.md` | Kurallar, kurulum ve çalıştırma komutları |

---

## 5. Elde Edilen Test ve Gerçek Çalıştırma Sonuçları

### A. Otomatik Test Kataloğu (`uv run pytest -q`)
Son düzenlemelerin ardından tüm test paketi hatasız geçti:
- **Sonuç:** `32 passed in 5.76s` (`tests/test_producer.py`, `tests/test_ratelock.py`, `tests/test_validator.py`, `tests/test_mavlink_and_zmq.py`, `tests/test_lora_and_receiver.py`, `tests/test_pipeline_scenarios.py`).
- Kapsanan uçtan uca senaryolar:
  - Normal uçuş (`count=4`), hedef tespiti (`count=12`, 2 toplu istek sınırı geçişi, `dropped:future_ts=0`), çevrimdışı yedek veri (`fail="offline"`), `inject` modunda aralık dışı veri (`out_of_range`), tüm hat bozuklukları (`line_fault="all"`), ZeroMQ HWM geri basıncı, LoRa aralık/boyut/tampon kilitleri, dönen log dosya boyutu sınırı ve `RealGemini` anahtar maskeleme testi.

### B. Gerçek Gemini (`gemini-3.5-flash-lite`) ile Elde Edilen Sonuçlar

#### 1) Tek Süreçli İlk Doğrulama (`gemsim.run_sim --real --scenario target`)
- `--speed 10` / `--speed 1` çalıştırmasında model `target` senaryosuna tam uydu: `#004`, `#005`, `#006` satırlarında 3 ardışık `target=True` üretildi.
- `producer.py` içindeki `_next_start()` düzeltmesi ile `dropped:ts_not_increasing` hatası ortadan kaldırıldı.

#### 2) Tam Uçtan Uca Hat — Hedef Senaryosu (`gemsim.pipeline --real --scenario target --count 4 --speed 10 --plain`)
- **Kaynak:** `real_gemini`, `api_calls: 1`, `api_batches_ok: 1`, `producer_last_error: null`.
- **Alıcı:** `rx_ok: 4`, `rx_api: 4`, `rx_target: 1` (`seq=004`, `uyarilar=['HEDEF']`).
- **Radyo bütçesi:** `max_seen_bytes: 39 B`, `within_budget: true`, `airtime_s: 0.13 sn`, `duty_cycle_1pct_min_interval_s: 13.0 sn` (`lock_blocked: 0`).
- **Pi 5 sınırları:** `all_processes_limited: true` (tüm süreçlerde `cpus: 2`, `mem_mb: 1024`), `total_peak_rss_mb: 196.09 MB` (`producer: 73.0 MB`, `packetizer: 41.49 MB`, `sender: 40.96 MB`, `receiver: 40.64 MB`).

#### 3) Tam Uçtan Uca Hat — Hat Bozucu ve Canlı TUI (`gemsim.pipeline --real --scenario normal --line-fault all --count 8 --speed 10`)
- **Kaynak:** `real_gemini`, `api_calls: 1`, `api_batches_ok: 1`, `Yedek: 0`, `429: 0`, `Hata: 0`, `BozukJSON: 0`, `producer_last_error: null`.
- **Hat bozukluklarının yakalanması (`tx_packets: 8`, `tx_bytes: 304 B`, `38 B/paket`):**
  - `seq=002` kaybı → `seq=003`'te `KAYIP(1)`
  - `seq=003` tekrarı → `TEKRAR` (`rx_duplicate: 1`)
  - `seq=004` gecikmesi → `seq=005`'ten sonra gelip `SIRASIZ` (`rx_out_of_order: 1`)
  - `seq=006` bozuk baytı → MAVLink v2 CRC reddi (`rx_crc_errors: 1`), `seq=007`'de `KAYIP(1)`
  - `seq=007` parçalanması → akış ayrıştırıcıda eksiksiz birleştirme
  - Toplam: `rx_ok: 7`, `rx_api: 7`, `rx_lost: 3`, `rx_duplicate: 1`, `rx_out_of_order: 1`, `rx_crc_errors: 1`.
- **Radyo bütçesi:** `max_seen_bytes: 38 B`, `within_budget: true`, `airtime_s: 0.1267 sn`, `duty_cycle_1pct_min_interval_s: 12.67 sn`, `lock_blocked: 0`.
- **Pi 5 sınırları:** `all_processes_limited: true`, `total_peak_rss_mb: 195.97 MB` (`producer: 72.95 MB`, `packetizer: 41.27 MB`, `sender: 41.08 MB`, `receiver: 40.67 MB`).

---

## 6. Açık Varsayımlar ve Fiziksel Pi 5'e Geçiş Notları

- **Doğrulanmayı bekleyen `TASLAK` noktalar:** Modül etiketi (E22-900T22S varsayımı), kesin hava hızı (2400 bps), %1 görev çevrimi ve kesin protokol alan/birim kuralları doğrulandığında yalnızca `gemsim/config.py` ve `gemsim/schema.py` (gerekirse `gemsim/mavlink/pisim.xml`) güncellenir.
- **Gerçek ağ kesintisi denemesi:** İnternet/WiFi kapatılarak `--real` çalıştırıldığında canlı TUI'de `Yedek` sayaçlarının arttığı görülebilir (sahte `--fail offline` ile otomatik testte doğrulanmıştır).
- **Donanıma geçiş:** Ubuntu'da `socat` ile açılan sanal seri port yerine Raspberry Pi 5 üzerinde donanım UART portu (`/dev/serial0` vb.) bağlanır; gönderim tarafındaki kilit, ZeroMQ ve MAVLink v2 katmanları değişmeden çalışır.
