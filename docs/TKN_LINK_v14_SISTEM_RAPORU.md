# TKN-Link v1.4 — Sistem ve Protokol Teknik Raporu

![TKN-Link v1.4 Paket Formatı ve Katmanlı Kapsülleme](./tkn_link_v14_paket_formati.jpg)

---

## 1. Sistem Ne Yapar?

TKN-Link v1.4, sabit kanat bir İHA'daki **Raspberry Pi 5** görev bilgisayarından, **E22-900T22S (868.125 MHz LoRa)** radyo modülü üzerinden yerdeki **PC Yer Kontrol İstasyonuna (YKİ)** tek yönlü, şifreli ve yasal yayın süresi sınırına uyan telemetri ve hedef tespit verisi ileten haberleşme sistemidir.

Protokol **iki standart katmanın hibrit birleşimidir**:
- **Pi içi (süreçler arası):** **ZeroMQ (XSUB/XPUB)** IPC soketleri (`ipc:///run/tkn/*`, izin `0700`). Pixhawk verisi, yapay zekâ tespitleri ve paketleyici birbirinden bağımsız çalışır.
- **Hava hattı (İHA → YKİ):** **MAVLink v2 (`TKN_SECURE`, msgid `50010`)** dış çerçevesi içinde **ChaCha20-Poly1305 AEAD** ile şifrelenmiş sabit düzenli big-endian ikili iç yük taşınır. YKİ tamamen salt okunurdur; hava hattına geri bayt yazmaz.

### Uçtan Uca Veri Akışı
```text
[Pixhawk TELEM2] ──MAVLink common──▶ tkn/pixhawk.py ──┐
                                                      ├─▶ ZeroMQ (telem.state / vision.detection)
[Kamera / AI]    ──JSON v2─────────▶ (harici süreç) ──┘          │
                                                                 ▼
                                               TelemetryGuard (D-01..D-12 denetim & ölçekleme)
                                                                 │
                                               TxScheduler (P0 > P1 > P2, +10/+25 s tekrar)
                                                                 │
                                               Katman 2: STATE (29/43 B) veya HEALTH (29 B)
                                               Katman 1: ChaCha20-Poly1305 Zarf (54 / 68 B)
                                               Katman 0.5: MAVLink v2 TKN_SECURE (67 / 81 B)
                                               Katman 0: E22 Ön Ek (00 02 12) → /dev/ttyAMA0
                                                                 │
                                                   LoRa 868.125 MHz (2400 bps)
                                                                 ▼
[PC YKİ] E22 USB-UART (+1 B RSSI) ──▶ MavlinkDeframer ──▶ ReceiverEngine ──▶ Dönen JSONL Log
```

---

## 2. Paket Formatı ve Katmanlı Kapsülleme

Yukarıdaki şemada görüldüğü gibi her paket **dıştan içe üç katman** hâlinde kapsüllenir.

### 2.1 Katman 0 & 0.5 — E22 Sabit Mod Ön Eki ve MAVLink v2 Çerçevesi (`TKN_SECURE`)

| Ofset (B) | Boyut | Alan | Değer / Teknik Açıklama |
|---:|---:|---|---|
| `0..2` | 3 B *(ops.)* | **E22 Ön Ek** | `00 02 12` (`ADDH=0x00`, `ADDL=0x02`, `CH=0x12` → 868.125 MHz). Yalnızca gerçek E22 donanımında (`fixed_mode_prefix=true`) UART'a yazılır; radyo bunu tüketir, havaya çıkmaz. |
| `0` | 1 B | **STX** | `0xFD` — MAVLink v2 başlangıç baytı. |
| `1` | 1 B | **LEN** | MAVLink yük uzunluğu (`1 + env_len` = `55` veya `69`; MAVLink v2 sondaki `0x00` baytlarını otomatik kırpar). |
| `2..3` | 2 B | **FLAGS** | `INCOMPAT=0x00`, `COMPAT=0x00` (MAVLink imzası kapalı; doğrulama içteki Poly1305 etiketindedir). |
| `4` | 1 B | **SEQ** | `0..255` dönen sıra numarası. YKİ bu alandan hava hattı paket kaybını (`mav_seq_lost`) hesaplar. |
| `5..6` | 2 B | **SYS / COMP** | `SYSID = 1` (İHA), `COMPID = 191` (`MAV_COMP_ID_ONBOARD_COMPUTER`). Farklı `SYSID` paketleri `mav_foreign` olarak elenir. |
| `7..9` | 3 B | **MSGID** | `50010` (`0x5A 0xC3 0x00`, little-endian) — özel `TKN_SECURE` mesajı (`tkn/mavlink/tkn.xml`). |
| `10` | 1 B | **`env_len`** | İçteki şifreli TKN zarfının gerçek boyutu: `54 B` (tespitsiz `STATE` / `HEALTH`) veya `68 B` (tespitli `STATE`). |
| `11..(10+env_len)` | 54 / 68 B | **`envelope`** | Katman 1 şifreli TKN zarfı. |
| Son 2 B | 2 B | **CRC-16** | `CRC-16/MCRF4XX` + `CRC_EXTRA`. Bozuk radyo gürültüsünü şifre çözme adımına gelmeden eler. |
| *(Sadece RX)* | +1 B *(ops.)* | **RSSI** | E22 alıcısı `rssi_trailer=true` iken CRC-16'nın hemen arkasına 1 bayt ekler: $\text{dBm} = -(256 - b)$. |

**Boyut özeti:** Havaya çıkan çerçeve tespitsiz **≤ 67 B**, tespitli **≤ 81 B** (E22 ön ekiyle maks. **84 B**; E22'nin 240 B TX tampon sınırının çok altındadır).

---

### 2.2 Katman 1 — Şifreli TKN Zarfı (`54 B` veya `68 B`, Big-Endian)

| Ofset (B) | Boyut | Alan | Açıklama |
|---:|---:|---|---|
| `0` | 1 B | **SYNC** | `0xA5` — İç zarf senkron baytı. |
| `1` | 1 B | **LEN** | Şifreli iç yük uzunluğu (`29` veya `43`; geçerli aralık `29..103`). |
| `2` | 1 B | **VER_TYPE** | Üst 4 bit sürüm (`0x2`), alt 4 bit tip: `0x21` = `STATE`, `0x22` = `HEALTH`. |
| `3..4` | 2 B | **SESSION** | `uint16` uçuş oturumu (`1..65534`). Her açılışta atomik olarak 1 artar; `65535`'te TX kilitlenir. |
| `5..8` | 4 B | **CTR** | `uint32` artan paket sayacı. 64-bit replay penceresi bunun üzerinden çalışır. |
| `9..(8+LEN)` | 29 / 43 B | **CIPHERTEXT** | ChaCha20 ile şifrelenmiş Katman 2 verisi. |
| Son 16 B | 16 B | **POLY1305 TAG** | 128-bit mesaj doğrulama kodu (MAC). Tek bit değişikliği `TAG_FAIL` üretir. |

**Kriptografi kuralları (`tkn/crypto.py`):**
- **Oturum Anahtarı (`K_s`):** `HKDF-SHA256(ikm=PSK_32B, salt=SESSION_2B_BE, info=b"TKN-Link v1 key", len=32)`
- **Nonce (12 B):** `0x01 (İHA→YKİ) || SESSION (2 B) || CTR (4 B) || 0x00×5`
- **AAD (9 B):** İlk 9 bayt (`SYNC..CTR`) şifresiz gider ama Poly1305 doğrulamasına dahildir; başlık değiştirilemez.
- **Gizlilik kuralı:** PSK (`/etc/tkn/psk`, `0600`), `K_s` ve `TAG` baytları hiçbir loga veya ekrana yazılmaz.

---

### 2.3 Katman 2 — İkili İç Yükler (Big-Endian)

#### A) `STATE` Temel Blok (`29 B`, `VER_TYPE = 0x21`)

| Ofset (B) | Tip | Alan | Ölçek / Birim | Geçerli Aralık (Uyarı Eşiği) | Sentinel (Bilinmiyor) |
|---:|---|---|---|---|---|
| `0..3` | `uint32` | `t_sample` | Unix sn | `now ± 120 s` (`>10 s` bayat) | — |
| `4..7` | `int32` | `lat` | `deg × 10⁷` | `±90°` (`>100 m/s` atlama uyarısı) | `0x7FFFFFFF` |
| `8..11` | `int32` | `lon` | `deg × 10⁷` | `±180°` | `0x7FFFFFFF` |
| `12..13` | `int16` | `alt_rel` | `m × 10` (dm) | `-20..+150 m` (`>120 m` uyarı) | `-32768` |
| `14..15` | `int16` | `roll` | `deg × 100` | `±180°` (`\|r\| > 75°` uyarı) | `-32768` |
| `16..17` | `int16` | `pitch` | `deg × 100` | `±90°` (`\|p\| > 45°` uyarı) | `-32768` |
| `18..19` | `uint16` | `yaw` | `deg × 100` | `0..359.99°` | `0xFFFF` |
| `20..21` | `uint16` | `gs` | `m/s × 100` | `0..80 m/s` (`>40 m/s` uyarı) | `0xFFFF` |
| `22..23` | `uint16` | `flags` | 16 bit alan | Bit `1..0`: `SRC` (`0` gemini, `1` yedek, `2` pixhawk) • Bit `3..2`: `VAL` (`0` OK, `1` bayat, `2` aralık dışı) • Bit `4`: `DP` (tespit var) • Bit `5`: `TEST` • Bit `9..6`: `SCENARIO` • Bit `10`: `CK` (saat senkron) • Bit `15..12`: rezerve (`0`) | — |
| `24` | `uint8` | `fc_mode` | 8 bit alan | Bit `7`: `ARMED`, Bit `6..0`: ArduPilot `custom_mode` | `0x7F` |
| `25` | `uint8` | `gps_fix_sats` | 8 bit alan | Bit `7..5`: `gps_fix` (`0..7`), Bit `4..0`: uydu (`0..31`) | `0x00` |
| `26` | `uint8` | `batt_pct` | `%` | `0..100` (`<20%` `BATT_LOW`) | `0xFF` |
| `27..28` | `uint16` | `sys_err` | 16 bit maske | Sistem hata bayrakları (`SysErr`) | — |

#### B) Opsiyonel Tespit Bloğu (`+14 B`, `flags.DP = 1`, Ofset `29..42`)

| Ofset (B) | Tip | Alan | Açıklama |
|---:|---|---|---|
| `29..32` | `int32` | `det_lat` | Hedef enlemi (`deg × 10⁷`) |
| `33..36` | `int32` | `det_lon` | Hedef boylamı (`deg × 10⁷`) |
| `37` | `uint8` | `det_class` | `1` = `hedef-A`, `2` = `hedef-B`, `3` = `hedef-C` |
| `38` | `uint8` | `det_conf` | Güven skoru (`0..100 %`) |
| `39` | `uint8` | `det_id` | Tespit kimliği (`1..255`) |
| `40` | `uint8` | `det_dt_s` | `t_sample - t_detected` (`0..255` sn) |
| `41` | `uint8` | `det_err_m` | Konum hata yarıçapı (m; `0xFF` = bilinmiyor) |
| `42` | `uint8` | `det_meta` | Bit `1..0`: `REP` (`0` ilk, `1` +10 s, `2` +25 s) • Bit `2`: `CV` • Bit `3`: `GPSD` • Bit `7..4`: rezerve |

#### C) Alternatif İç Yük: `HEALTH` (`29 B`, `VER_TYPE = 0x22`)
Sırasıyla: `uptime_s` (4B), `tx_count` (4B), `airtime_ms_1h` (4B), `sys_err` (2B), `blk_flags` (2B — `D01..D12`), `backup_since_s` (2B), `cpu_temp_c` (1B `int8`), `cpu_load` (1B), `ram_pct` (1B), `queue_len` (1B), `tx_gate` (1B: bit `1..0` gate, bit `2` profil), `cnt_defer` (2B), `cnt_uart_err` (1B), `cnt_guard_block` (2B), `px_age_s` (1B; `255`=bağlantı yok).

---

## 3. Projedeki Tüm Bileşenler ve Modül Haritası

| Dosya | Sorumluluğu |
|---|---|
| `tkn/bus.py` | Pi içi ZeroMQ XSUB/XPUB vekili (`ipc:///run/tkn/*`, `0700`). `telem.state` için `ZMQ_CONFLATE=1`, `vision.detection` için ayrı sokette `ZMQ_CONFLATE=0`. |
| `tkn/pixhawk.py` | Pixhawk'tan MAVLink `common` (`HEARTBEAT`, `GLOBAL_POSITION_INT`, `ATTITUDE`, `VFR_HUD`, `GPS_RAW_INT`, `SYS_STATUS`) okur, `v=2` JSON kaydına çevirip ZeroMQ'ya basar. Simülasyon için `FakePixhawk` içerir. |
| `tkn/producer.py` | Test/simülasyon üreticisi (sahte/gerçek Gemini + hata anında `yedek_veri` ve `0x0006` bayrağı). |
| `tkn/guard.py` | `TelemetryGuard`: `D-01..D-12` denetimleri (şema, sürüm, NaN/Inf, fiziksel aralık, >120 m uyarı, zaman sırası, >10 s bayatlık, >100 m/s hız atlaması, kaynak/test kilidi). Bozuk veri gelirse son geçerli durumu `VAL=1` (bayat) olarak döndürür. |
| `tkn/codec.py` | `StatePayload`, `DetectionBlock`, `HealthPayload` big-endian paketleme/çözme, sentinel ve enum/aralık doğrulaması. |
| `tkn/crypto.py` | `HKDF-SHA256`, `ChaCha20-Poly1305` mühürleme/çözme, AAD ve başlık doğrulaması, E22 sabit mod ön eki. |
| `tkn/mavlink/` | `tkn.xml`, `mavgen` üretimi `dialect.py`, `MavlinkFramer` / `MavlinkDeframer` (CRC-16, `SYSID`, `SEQ`, E22 RSSI son eki). |
| `tkn/ledger.py` | Saatlik **36 s (%1 duty-cycle)** kalıcı hava süresi defteri (`max(Model A, Model B)`). Atomik yazım; dosya yoksa güvenli varsayım olarak `18 s` yüklü başlar. |
| `tkn/scheduler.py` | Öncelikli zamanlayıcı (`P0` tespit > `P1` 60 s periyodik durum > `P2` sağlık). Maks. 8 tespit kuyruğu, +10/+25 s tekrarlar, %25 (`9 s`) P0 rezervi. |
| `tkn/uart.py` | Son savunma hattı (`TxGate`: `DISARMED`/`ARMED`/`LOCKED`). `field` profilinde 0 bayt ile başlar; `min_gap_s=5 s`, `write_timeout=1 s`, 3 ardışık `OSError` veya `session=65535` durumunda kalıcı kilit. |
| `tkn/yki.py` | `ReceiverEngine` (`HUNT/HDR/BODY/VERIFY/RESYNC`, 512 B tampon limiti, 200 ms gövde zaman aşımı), 64-bit kalıcı `ReplayWindow`, zaman kalkanları, `DET_CONFLICT`, okunabilir Türkçe log özeti. |
| `tkn/sysmon.py` | Gerçek Pi 5 `/sys` sıcaklık, `/proc/meminfo` RAM, CPU yükü, saat senkron kontrolü ve SD kart korumalı dönen JSONL yazıcı (`2 MiB × 3`). |
| `tkn/uav_node.py` | **Raspberry Pi 5 uçuş servisi (`tkn-uav`):** Tek süreç + 3 iş parçacığı (~55–65 MB RSS), `SIGTERM` uyumlu, Pixhawk otomatik yeniden bağlanma. |
| `tkn/yki_node.py` | **PC YKİ alıcısı (`tkn-yki`):** E22 USB-UART'tan okur, MAVLink + AEAD doğrular, okunabilir özet veya `--json` yazar. |
| `tkn/ctl.py` | Uzaktan kapı kontrolü (`tkn-ctl arm / disarm / unlock / status`). |
| `tkn/runner.py` | Ubuntu üzerinde `socat` ile tüm zinciri (Pixhawk + Producer + Packager + YKİ) tek komutta koşturan simülatör (`--count 0` ile sürekli akış destekli). |

---

## 4. Raspberry Pi 5 Donanım Sınırları ve Sürekli Çalışma Güvenliği

Sistem, operatör durdurana kadar saatlerce kesintisiz çalışacak biçimde sınırlandırılmıştır:

| Kaynak | Uygulanan Koruma |
|---|---|
| **RAM** | `tkn-uav` tek süreçte **~55–65 MB RSS** tüketir. `systemd` cgroup v2: `MemoryHigh=180M`, `MemoryMax=256M`, `OOMScoreAdjust=-200`. ARM64'te sorun çıkaran `RLIMIT_AS` kullanılmaz. Tüm bellek içi yapılar (`det_queue ≤ 8`, `detections ≤ 16/id`, `ks_cache ≤ 8`, `ledger` 1 saat budamalı) üst sınırlıdır. |
| **CPU & Sıcaklık** | `CPUAffinity=0 1`, `CPUQuota=50%`, `TasksMax=32` (çekirdek 2–3 görüntü işleme için serbest kalır). SoC `≥ 80°C` → `CPU_THERMAL`, RAM `≥ %85` → `RAM_HIGH` uyarısı `HEALTH` paketinde YKİ'ye gider. |
| **SD Kart** | JSONL loglar `2 MiB × 3 yedek` (~8 MiB tavan) ile döner; normal uçuşta günde `< 1 MB` yazım olur. `ProtectSystem=strict` ile yalnızca `/var/lib/tkn` ve `/run/tkn` yazılabilirdir. |
| **Radyo (E22)** | `tx_power_dbm = 10` (yasal 25 mW e.r.p. sınırı için anten kazancı `≤ 3 dBi` ise `13 dBm`, `> 3 dBi` ise `10 dBm`). `min_gap_s = 5 s` + `36 s / saat` (%1 duty-cycle) kilidi ile radyo zamanın %99'unda dinlenmededir; ısınma veya 240 B tampon taşması oluşmaz. |

---

## 5. Kurulum, Aktarım ve Doğrulama

- **Ubuntu → Pi 5 aktarımı:** `./deploy/transfer_to_pi.sh pi@<PI_IP>`
- **Pi 5 tek komutluk kurulum:** `ssh pi@<PI_IP> 'cd ~/tkn-link && sudo ./deploy/install_pi5.sh'`
- **Pi 5 yapılandırması:** `config.pi5.toml` → `/etc/tkn/config.toml` (`/dev/ttyAMA0` E22, `/dev/ttyAMA1` Pixhawk, `tx_profile = "field"`).
- **PC YKİ çalıştırma:** `uv run tkn-yki --config config.yki.toml` (Pi'deki `/etc/tkn/psk` ile aynı 32 B anahtar gereklidir).
- **Test durumu:** `uv run pytest -v` → **22/22 PASSED** (Bölüm 13 bit-çevirme vektörleri, MAVLink v2 sondaki `0x00` Poly1305 sıfır kırpma geri tamamlama testi, fuzz/resync, 200 ms timeout, `DISARMED`/`LOCKED` 0 bayt, `D-01..D-12`, kalıcı replay & zaman kalkanı, E22 RSSI son eki, dönen log rotasyonu ve canlı `socat` uçtan uca testleri).
- **Faz 2 donanım kalibrasyon notu (açık madde):** Gerçek E22-900T22S modülü üzerinde **AUX pini** ile fiziksel yayın süresi (LOW darbe genişliği) ölçümü henüz donanımda yapılmamıştır; bu ölçüm tamamlanana kadar `tkn/ledger.py` içindeki muhafazakâr `max(Model A, Model B)` üst sınır modeli kullanılmaktadır. Ayrıca E22 modülünün kendi flash ayarlarında (`REG2`) TX gücünün `config.pi5.toml`'daki `tx_power_dbm = 10` (veya `≤ 3 dBi` antende `13 dBm`) ile eşleştiği sahada doğrulanmalıdır.
