# TKN-Link v1.4 (MAVLink + ZeroMQ Hibrit) Teknik Protokol Şartnamesi

**Sürüm:** 1.4  
**Hedef Platform:** Sabit Kanat İHA — Raspberry Pi 5 (ARM64) → E22-900T22S (868 MHz LoRa) → PC YKİ (Yer Kontrol İstasyonu)  
**Yön:** Tek yönlü hava hattı (İHA → YKİ); YKİ tamamen salt okunurdur.

---

## 1. Mimari Genel Bakış

TKN-Link v1.4, **4 katmanlı hibrit** bir mimari kullanır:

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│                        RASPBERRY PI 5 (İHA / tkn-uav)                       │
│                                                                             │
│  [Pixhawk TELEM2] ──MAVLink v2 (common)──▶ tkn/pixhawk.py                   │
│                                                  │ (telem.state, JSON v=2)  │
│  [Kamera / AI]    ───────────────────────────────┼──▶ ZeroMQ XSUB/XPUB      │
│                                (vision.detection)│    (ipc:///run/tkn, 0700)│
│                                                  ▼                          │
│                           TelemetryGuard (D-01..D-12 denetim & ölçekleme)   │
│                                                  │                          │
│                           TxScheduler (P0 > P1 > P2, +10/+25 s tekrar)      │
│                                                  │                          │
│                           Katman 2: Big-Endian STATE (29/43 B) / HEALTH 29B │
│                           Katman 1: ChaCha20-Poly1305 TKN Zarfı (54 / 68 B) │
│                           Katman 0.5: MAVLink v2 TKN_SECURE (67 / 81 B)     │
│                           Katman 0: E22 Sabit Mod Ön Eki (00 02 12) + UART  │
└──────────────────────────────────────────────────┼──────────────────────────┘
                                                   │ 868.125 MHz LoRa (2400 bps)
                                                   ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                          PC YKİ (tkn-yki / Salt Okunur)                     │
│                                                                             │
│  E22 USB-UART (+1 B RSSI) ──▶ MavlinkDeframer (CRC-16, SYSID, SEQ, RSSI)    │
│                           ──▶ ReceiverEngine (AEAD, 64-bit Replay, Zaman)   │
│                           ──▶ Dönen JSONL Olay Günlüğü (yki_events.jsonl)   │
└─────────────────────────────────────────────────────────────────────────────┘
```

### Temel Tasarım Hedefleri
- **Standartlık + Güvenlik:** Hava hattında standart **MAVLink v2** çerçevesi (`CRC-16`, `SYSID`/`COMPID`, `SEQ`), içinde **ChaCha20-Poly1305 AEAD** gizlilik, bütünlük ve replay koruması.
- **Süreç İzolasyonu:** Pi içi haberleşme **ZeroMQ XSUB/XPUB** IPC soketleriyle (`0700`); durum verisinde bayat veri birikmesini önlemek için `ZMQ_CONFLATE = 1`, hedef tespitlerinde kayıt kaybetmemek için ayrı sokette `ZMQ_CONFLATE = 0`.
- **Yasal ve Donanım Uyumluluğu:** Avrupa 868 MHz ISM bandı **%1 duty-cycle** sınırı (36 s / saat) kalıcı defter ile zorunlu kılınır; Pi 5'te tek süreçte ~55–65 MB RSS ve en fazla 2 CPU çekirdeği kullanılır.

---

## 2. Katman 0: Fiziksel ve Radyo Katmanı (E22-900T22S)

| Parametre | Faz 1 (Ubuntu + `socat`) | Faz 2 (Raspberry Pi 5 + E22) |
|---|---|---|
| Verici UART | `/tmp/tkn_tx` | `/dev/ttyAMA0` (GPIO 14/15) |
| Alıcı UART | `/tmp/tkn_rx` | `/dev/ttyUSB0` |
| Baudrate | `115200` (`write_timeout=1.0 s`) | `115200` (`write_timeout=1.0 s`) |
| Frekans / Kanal | — | `868.125 MHz` (`CH = 0x12`) |
| Hava Hızı (`air_rate_bps`) | `2400 bps` | `2400 bps` |
| Sabit Mod Ön Eki (`fixed_mode_prefix`) | `false` | `true` → `0x00 0x02 0x12` (`ADDH=0`, `ADDL=2`, `CH=18`) |
| Alıcı RSSI Son Eki (`rssi_trailer`) | `false` | `true` (E22 her paketin sonuna 1 B RSSI ekler) |
| E22 TX Tampon Limiti | 240 B | 240 B (en büyük çerçeve: `3 + 81 = 84 B`, üst sınır `144 B`) |

### Hava Süresi (Airtime) Tahmin Modeli
Duty-cycle hesabında iyimser hataları önlemek için iki modelin büyüğü alınır (`tkn/ledger.py`):

$$t_{\text{raw}} = \frac{8 \cdot N_{\text{wire}}}{R_{\text{air}}}, \qquad t_{\text{air}} = \max\!\big(0.15 + 1.25\,t_{\text{raw}},\; 1.50\,t_{\text{raw}}\big)$$

- $N_{\text{wire}}$: Havaya çıkan gerçek bayt sayısı (MAVLink çerçevesi + aktifse 3 B sabit mod ön eki).
- 2400 bps'de 67 B çerçeve ≈ `0.429 s`, 81 B çerçeve ≈ `0.488 s`.

---

## 3. Katman 0.5: Hava Hattı MAVLink v2 Çerçeveleme (`TKN_SECURE`)

Kaynak: `tkn/mavlink/tkn.xml`, `tkn/mavlink/__init__.py`

```xml
<message id="50010" name="TKN_SECURE">
  <field type="uint8_t" name="env_len" units="bytes"/>
  <field type="uint8_t[128]" name="envelope"/>
</message>
```

### Bayt Haritası (Wire Düzeni)

| Ofset (B) | Boyut | Alan | Değer / Açıklama |
|---:|---:|---|---|
| `0..2` | 3 B *(ops.)* | **E22 Sabit Mod Ön Eki** | `0x00 0x02 0x12` (`fixed_mode_prefix=true` iken; E22 radyo tarafından tüketilir) |
| `0` | 1 B | **STX** | `0xFD` (MAVLink v2 başlangıç baytı) |
| `1` | 1 B | **PAYLOAD_LEN** | `1 + env_len` (sondaki `0x00` baytları MAVLink v2 zero-trimming ile kırpılır; tespitsiz `≤ 55`, tespitli `≤ 69`) |
| `2` | 1 B | **INCOMPAT_FLAGS** | `0x00` |
| `3` | 1 B | **COMPAT_FLAGS** | `0x00` |
| `4` | 1 B | **SEQ** | `0..255` artan paket sırası (YKİ kayıp tespiti: `gap = (seq - last - 1) % 256`; `gap < 128` ise kayıp sayılır) |
| `5` | 1 B | **SYSID** | `1` (İHA kimliği; YKİ `expected_sysid=1` dışındakileri `mav_foreign` olarak eler) |
| `6` | 1 B | **COMPID** | `191` (`MAV_COMP_ID_ONBOARD_COMPUTER`) |
| `7..9` | 3 B | **MSGID** | `50010` (`0x5A 0xC3 0x00`, little-endian) |
| `10` | 1 B | **`env_len`** | İçteki TKN zarfının gerçek uzunluğu (`54` veya `68`; geçerli `1..128`) |
| `11..(10+env_len)` | 54 veya 68 B | **`envelope`** | Katman 1 Şifreli TKN Zarfı |
| Son 2 B | 2 B | **CRC-16** | `CRC-16/MCRF4XX` + `CRC_EXTRA` |
| *(YKİ RX)* | +1 B *(ops.)* | **E22 RSSI** | `rssi_trailer=true` iken CRC-16'nın hemen ardından gelen bayt: $\text{dBm} = -(256 - b)$ |

- **Geriye Dönük Uyumluluk:** `config.toml` içinde `[mavlink] air_framing = "raw"` seçilirse Katman 0.5 atlanır ve çıplak v1.3 TKN zarfı doğrudan gönderilir.

---

## 4. Katman 1: Şifreli TKN Zarfı ve Kriptografi

Kaynak: `tkn/crypto.py`  
**Bayt sırası:** Big-Endian (`HDR_FMT = ">BBBHI"`).

| Ofset (B) | Boyut | Alan | Tip | Açıklama |
|---:|---:|---|---|---|
| `0` | 1 B | **`SYNC`** | `uint8` | Sabit `0xA5` |
| `1` | 1 B | **`LEN`** | `uint8` | Düz/şifreli iç yük uzunluğu (`29..103`; `STATE`=29, `STATE+DET`=43, `HEALTH`=29) |
| `2` | 1 B | **`VER_TYPE`** | `uint8` | Bit `7..4`: protokol sürümü (`0x2` = v2). Bit `3..0`: mesaj tipi (`0x1` = `STATE` → `0x21`, `0x2` = `HEALTH` → `0x22`) |
| `3..4` | 2 B | **`SESSION`** | `uint16` | Her açılışta atomik (`fsync` + `os.replace`) 1 artan oturum numarası (`1..65534`; `65535`'te TX kalıcı olarak kilitlenir) |
| `5..8` | 4 B | **`CTR`** | `uint32` | Oturum içi tekdüze artan paket sayacı (`1..2³²-1`) |
| `9..(8+LEN)` | `LEN` B | **`CIPHERTEXT`** | `bytes` | ChaCha20 ile şifrelenmiş Katman 2 iç yükü |
| `(9+LEN)..(24+LEN)` | 16 B | **`TAG`** | `bytes` | Poly1305 AEAD doğrulama etiketi |

### Kriptografik Ayrıntılar
1. **PSK:** 32 baytlık ön-paylaşımlı anahtar (`/etc/tkn/psk`, dosya izni `0600`). Hiçbir loga, JSONL dosyasına veya ekrana yazılmaz.
2. **Oturum Anahtarı Türetme (`K_s`):**
   - Algoritma: `HKDF-SHA256`
   - `IKM = PSK` (32 B), `salt = SESSION.to_bytes(2, "big")`, `info = b"TKN-Link v1 key"`, çıktı uzunluğu = `32 B`.
3. **AEAD Şifreleme:**
   - Algoritma: `ChaCha20-Poly1305` (RFC 8439)
   - **Nonce (12 B):** `0x01 (DIR_UAV_TO_YKI) || SESSION (2 B, BE) || CTR (4 B, BE) || 0x00×5`
   - **AAD (9 B):** Zarfın ilk 9 baytı (`SYNC | LEN | VER_TYPE | SESSION | CTR`). Başlıktaki tek bir bitin bile değiştirilmesi `TAG_FAIL` üretir.
4. **Boyut Sınırı:** `MAX_ENVELOPE_SIZE = 128 B` (`9 + 103 + 16`).

---

## 5. Katman 2: İkili İç Yükler (Big-Endian)

Kaynak: `tkn/codec.py`

### 5.1 `STATE` Mesajı (`VER_TYPE = 0x21`)

**Temel Blok (`STATE_BASE_FMT = ">IiihhhHHHBBBH"`, 29 B):**

| Ofset (B) | Tip | Alan | Ölçek / Birim | Geçerli Fiziksel Aralık | Operasyonel Uyarı | Sentinel ("bilinmiyor") |
|---:|---|---|---|---|---|---|
| `0..3` | `uint32` | `t_sample` | Unix sn | `now ± 120 s` (saat senkronsa) | `>10 s` eski → `STALE`; `+2..+120 s` → `TIME_FUTURE` | — |
| `4..7` | `int32` | `lat` | `deg × 10⁷` | `[-900_000_000, +900_000_000]` | Ardışık hız `>100 m/s` → `JUMP` | `0x7FFFFFFF` |
| `8..11` | `int32` | `lon` | `deg × 10⁷` | `[-1_800_000_000, +1_800_000_000]` | Ardışık hız `>100 m/s` → `JUMP` | `0x7FFFFFFF` |
| `12..13` | `int16` | `alt_rel` | `m × 10` (dm) | `[-200, +1500]` (`-20..+150 m`) | `> 1200` (`>120 m`) → `OP_ALT` / `ALT_OVER_120` | `-32768` (`0x8000`) |
| `14..15` | `int16` | `roll` | `deg × 100` (cdeg) | `[-18000, +18000]` (`±180°`) | `\|roll\| > 7500` (`>75°`) → `OP_ATT` | `-32768` (`0x8000`) |
| `16..17` | `int16` | `pitch` | `deg × 100` (cdeg) | `[-9000, +9000]` (`±90°`) | `\|pitch\| > 4500` (`>45°`) → `OP_ATT` | `-32768` (`0x8000`) |
| `18..19` | `uint16` | `yaw` | `deg × 100` (cdeg) | `[0, 35999]` (`0..359.99°`) | — | `0xFFFF` |
| `20..21` | `uint16` | `gs` | `m/s × 100` (cm/s) | `[0, 8000]` (`0..80 m/s`) | `> 4000` (`>40 m/s`) → `OP_SPEED` | `0xFFFF` |
| `22..23` | `uint16` | `flags` | 16 bit alan | *(aşağıda)* | Bit `15..12 ≠ 0` → `RSV_BITS` | — |
| `24` | `uint8` | `fc_mode` | 8 bit alan | Bit `7`: `ARMED`, Bit `6..0`: ArduPilot `custom_mode` (`0..126`) | — | `0x7F` |
| `25` | `uint8` | `gps_fix_sats` | 8 bit alan | Bit `7..5`: `gps_fix` (`0..7`), Bit `4..0`: `sats` (`0..31`) | `src=pixhawk` & `gps_fix<3` → `GPS_DEGRADED` | `0x00` |
| `26` | `uint8` | `batt_pct` | `%` | `[0, 100]` | `< 20%` → `BATT_LOW` | `0xFF` |
| `27..28` | `uint16` | `sys_err` | 16 bit maske | `SysErr` (Bölüm 5.3) | `≠ 0` → `RxWarn.TX_SYS_ERR` | — |

#### `flags` Bit Haritası (16 bit — Ofset `22..23`)

| Bitler | Maske | Alan | Değerler |
|---|---|---|---|
| `1..0` | `0x0003` | `SRC` | `00`=`gemini_canli`, `01`=`yedek_veri` (`SRC_BACKUP`), `10`=`pixhawk`, `11`=geçersiz (`ENUM_INVALID`) |
| `3..2` | `0x000C` | `VAL` | `00`=OK, `01`=bayat (`VAL_NOT_OK`), `10`=aralık dışı (`VAL_NOT_OK`), `11`=geçersiz (`ENUM_INVALID`) |
| `4` | `0x0010` | `DP` | `0`=tespitsiz (29 B), `1`=tespit bloğu ekli (43 B). `DP` ile `LEN` uyuşmazsa `PAYLOAD_LEN_MISMATCH` |
| `5` | `0x0020` | `TEST` | `1`=test enjeksiyon modu (`RxWarn.TEST_MODE`) |
| `9..6` | `0x03C0` | `SCENARIO` | 4 bitlik senaryo kimliği (`0..15`) |
| `10` | `0x0400` | `CK` | `1`=verici saati senkron; `0`=senkron değil (`RxWarn.TX_CLK_UNSYNC`) |
| `11` | `0x0800` | — | Kullanılmıyor (`0`) |
| `15..12` | `0xF000` | `RSV` | Rezerve (`0` olmalı; aksi hâlde `RxWarn.RSV_BITS`) |

**Opsiyonel Tespit Bloğu (`DET_FMT = ">iiBBBBBB"`, 14 B — Yalnızca `flags.DP = 1`, Ofset `29..42`):**

| Ofset (B) | Tip | Alan | Aralık / Açıklama |
|---:|---|---|---|
| `29..32` | `int32` | `det_lat` | Hedef enlemi (`deg × 10⁷`; sentinel yasak, aralık dışı `RangeMask.DET_LAT`) |
| `33..36` | `int32` | `det_lon` | Hedef boylamı (`deg × 10⁷`; sentinel yasak, aralık dışı `RangeMask.DET_LON`) |
| `37` | `uint8` | `det_class` | `1`=hedef-A, `2`=hedef-B, `3`=hedef-C (diğerleri `ENUM_INVALID`) |
| `38` | `uint8` | `det_conf` | Güven skoru (`0..100 %`; `>100` → `RangeMask.DET_CONF`) |
| `39` | `uint8` | `det_id` | Tespit kimliği (`1..255`; `0` → `ENUM_INVALID`) |
| `40` | `uint8` | `det_dt_s` | `clamp(t_sample - t_detected, 0, 255)` sn |
| `41` | `uint8` | `det_err_m` | Konum hata yarıçapı (m); `0xFF`=sentinel (`RxWarn.SENTINEL`) |
| `42` | `uint8` | `det_meta` | Bit `1..0`: `REP` (`00`=ilk, `01`=+10 s, `10`=+25 s, `11`=`ENUM_INVALID`); Bit `2`: `CV`; Bit `3`: `GPSD`; Bit `7..4`: rezerve (`0`) |

> **Not:** `CV = 0` veya `GPSD = 1` ise YKİ `RxWarn.DET_UNTRUSTED` uyarısı üretir.

---

### 5.2 `HEALTH` Mesajı (`VER_TYPE = 0x22`, `HEALTH_FMT = ">IIIHHHbBBBBHBHB"`, 29 B)

| Ofset (B) | Tip | Alan | Açıklama |
|---:|---|---|---|
| `0..3` | `uint32` | `uptime_s` | Servisin açık kalma süresi (sn) |
| `4..7` | `uint32` | `tx_count` | Oturum boyunca gönderilen paket adedi |
| `8..11` | `uint32` | `airtime_ms_1h` | Son 1 saatte harcanan hava süresi (ms; limit `36000 ms`) |
| `12..13` | `uint16` | `sys_err` | Anlık 16 bitlik `SysErr` bayrakları |
| `14..15` | `uint16` | `blk_flags` | Son `HEALTH`'tan beri biriken `D01..D12` bayrakları (`SENT` sonrası sıfırlanır) |
| `16..17` | `uint16` | `backup_since_s` | Yedek veri modunda geçen süre (sn) |
| `18` | `int8` | `cpu_temp_c` | Pi 5 SoC sıcaklığı (`-128..127 °C`) |
| `19` | `uint8` | `cpu_load` | 1 dk CPU yükü (`0..100 %`) |
| `20` | `uint8` | `ram_pct` | RAM kullanımı (`0..100 %`) |
| `21` | `uint8` | `queue_len` | Tespit kuyruğundaki öğe sayısı (`0..8`) |
| `22` | `uint8` | `tx_gate` | Bit `1..0`: `00`=`DISARMED`, `01`=`ARMED`, `10`=`LOCKED`, `11`=`ENUM_INVALID`; Bit `2`: `PRF` (`0`=`field`, `1`=`test`); Bit `7..3`: rezerve (`0`) |
| `23..24` | `uint16` | `cnt_defer` | Duty-cycle nedeniyle ertelenen yayın sayısı (`0..65535`) |
| `25` | `uint8` | `cnt_uart_err` | Toplam UART yazma hatası (`0..255`) |
| `26..27` | `uint16` | `cnt_guard_block` | Guard tarafından engellenen kayıt sayısı (`0..65535`) |
| `28` | `uint8` | `px_age_s` | Son Pixhawk mesajının yaşı (sn; `255`=hiç mesaj yok) |

---

### 5.3 Bit Maskeleri ve Sonuç Kodları

#### `SysErr` (16 bit)
| Bit | Hex | Ad | Tetikleyici |
|---:|---|---|---|
| 0 | `0x0001` | `UART_WRITE_ERR` | Seri porta yazma / `write_timeout` hatası |
| 1 | `0x0002` | `GEMINI_API_ERR` | Gemini API erişim/JSON hatası |
| 2 | `0x0004` | `BACKUP_ACTIVE` | `src="yedek_veri"` aktif (`GEMINI_API_ERR` ile birlikte `0x0006`) |
| 3 | `0x0008` | `QUEUE_OVERFLOW` | 8'li tespit kuyruğu dolup en eski öğe düşürüldü |
| 4 | `0x0010` | `CPU_THERMAL` | Pi 5 SoC sıcaklığı `≥ 80 °C` |
| 5 | `0x0020` | `RAM_HIGH` | Pi 5 RAM kullanımı `≥ 85 %` |
| 6 | `0x0040` | `CLOCK_UNSYNC` | Sistem saati senkron değil |
| 7 | `0x0080` | `LEDGER_DEFERRED` | Duty-cycle bütçesi nedeniyle paket ertelendi |
| 8 | `0x0100` | `PIXHAWK_LINK_LOST` | Pixhawk'tan `> 5 s` veri gelmedi |
| 9 | `0x0200` | `GPS_DEGRADED` | Pixhawk `gps_fix < 3` |
| 10 | `0x0400` | `BATT_LOW` | Batarya `< %20` |
| 11 | `0x0800` | `ALT_OVER_120` | Bağıl irtifa `> 120 m` AGL |
| 12 | `0x1000` | `GUARD_BLOCKING` | Guard bir kaydı engelledi |
| 13 | `0x2000` | `VISION_ERR` | Görü modülü hatası |
| 14 | `0x4000` | `DISK_IO_ERR` | Log/defter yazma `OSError` |
| 15 | `0x8000` | `TX_LOCKED` | 3 ardışık UART hatası veya `session=65535` ile TX kilitlendi |

#### `BlkFlags` (12 bit — Guard Denetimleri `D-01..D-12`)
| Bit | Kod | Denetim | Davranış |
|---:|---|---|---|
| 0 | `D01_SCHEMA` | Eksik/yanlış tipli alan | Engelle (son geçerli durum `VAL=1` döner) |
| 1 | `D02_CONTRACT_VER` | `v != 2` | Engelle |
| 2 | `D03_NAN_INF` | `NaN` veya `±Inf` | Engelle |
| 3 | `D04_RANGE` | Fiziksel sınır dışı / kırpma | Normal modda engelle (`test_mode`'da `VAL=2`) |
| 4 | `D05_OP_WARN` | `alt>120 m`, `\|roll\|>75°`, `\|pitch\|>45°`, `gs>40 m/s` | Uyarı ile geçir |
| 5 | `D06_TIME_ORDER` | `t_sample` geriye gitti veya `> now + 2 s` | Engelle |
| 6 | `D07_STALE` | `now - t_sample > 10 s` | `VAL=1` (bayat) ile geçir |
| 7 | `D08_CONTINUITY` | Ardışık iki konum arası hız `> 100 m/s` | Engelle |
| 8 | `D09_SIZE` | Boyut sınırı ihlali | Engelle |
| 9 | `D10_INVALID_SRC` | `src` geçersiz | Engelle |
| 10 | `D11_TEST_INJECT` | `allow_test_inject=False` iken `test_mode=True` | Engelle |
| 11 | `D12_NO_VALID_DATA` | Hiç geçerli durum yokken engel oluştu | `state=None` döndür |

#### `TxResult` ve `RxResult` Kodları
- **`TxResult`:** `0x00 SENT`, `0x80 DEFER_LEDGER`, `0x81 DEFER_MIN_GAP`, `0x82 REFUSE_SIZE`, `0x83 REFUSE_GATE`, `0x84 UART_ERR`, `0x85 LOCKED_SKIP`, `0x86 REFUSE_SESSION_LIMIT`.
- **`RxResult`:**
  - Kabul: `0x00 OK`, `0x01 OK_OOO` (pencere içi sırasız, `latest_state` geri alınmaz), `0x02 OK_NEW_SESSION`.
  - Çerçeve: `0x10 SYNC_DISCARD`, `0x11 LEN_INVALID`, `0x12 VER_UNSUPPORTED`, `0x13 TYPE_UNKNOWN`, `0x14 BODY_TIMEOUT` (200 ms), `0x15 BUF_OVERFLOW` (>512 B).
  - Kripto/Replay: `0x20 TAG_FAIL`, `0x30 DUPLICATE`, `0x31 TOO_OLD` (≥64 paket eski), `0x32 OLD_SESSION`, `0x33 OLD_TIME` (`< now - 120 s`).
  - İçerik/Anlamsal: `0x40 PAYLOAD_LEN_MISMATCH`, `0x41 ENUM_INVALID`, `0x50 RANGE_INVALID` (`RangeMask` ile), `0x51 STALE`, `0x52 TIME_FUTURE` (`+2..+120 s`), `0x53 JUMP` (`>100 m/s`).

---

## 6. Katman 3: Pi İçi ZeroMQ ve Pixhawk Köprüsü

### ZeroMQ Olay Yolu (`tkn/bus.py`)
- **Dizin & İzin:** `/run/tkn` (`chmod 0700`), uç noktalar: `ipc:///run/tkn/xsub`, `ipc:///run/tkn/xpub`, `ipc:///run/tkn/ctl`.
- **Çerçeve Biçimi:** Tek parçalı `<konu> <UTF-8 JSON>`.
- **Soket Politikası:**
  - `telem.state` → `ZMQ_CONFLATE = 1` (kuyruk birikmez, her zaman en son konum/tutum işlenir).
  - `vision.detection` → **Ayrı sokette** `ZMQ_CONFLATE = 0`, `RCVHWM = 100` (arka arkaya gelen tespitler kaybolmaz).
  - `ctl` → `ZMQ_REP` (`arm`, `disarm`, `unlock`, `status`).

### JSON Sözleşmeleri (`CONTRACT_VERSION = 2`)
- **`telem.state`:**
  ```json
  {
    "v": 2, "t_sample": 1797249600, "seq": 42, "src": "pixhawk",
    "lat_deg": 39.9334, "lon_deg": 32.8597, "alt_rel_m": 85.3,
    "roll_deg": 3.25, "pitch_deg": -1.5, "yaw_deg": 270.0, "gs_ms": 18.5,
    "fc_mode": 138, "gps_fix": 3, "sats": 12, "batt_pct": 78,
    "gemini_api_failed": false, "px_age_s": 0
  }
  ```
- **`vision.detection`:**
  ```json
  {
    "v": 2, "t_detected_s": 1797249596, "seq": 42, "src": "vision",
    "det_id": 1, "det_lat_deg": 39.934125, "det_lon_deg": 32.86025,
    "det_class": 1, "det_conf": 87, "det_err_m": 12, "cv": true, "gpsd": false
  }
  ```

### Pixhawk MAVLink Köprüsü (`tkn/pixhawk.py`)
Standart `common` dialect mesajları okunup birleştirilir:
`HEARTBEAT` (GCS/companion filtrelenir) → `fc_mode`; `GLOBAL_POSITION_INT` → `lat_deg`, `lon_deg`, `alt_rel_m`; `ATTITUDE` → `roll_deg`, `pitch_deg`, `yaw_deg`; `VFR_HUD` → `gs_ms`; `GPS_RAW_INT` → `gps_fix`, `sats`; `SYS_STATUS` → `batt_pct`.

---

## 7. Zamanlayıcı, Önceliklendirme ve Hava Süresi Defteri

1. **Öncelik Sırası:** `P0` (Tespitli `STATE`, 68 B zarf) > `P1` (Periyodik `STATE`, 60 s aralıkla, 54 B zarf) > `P2` (`HEALTH`, açılışta 1 kez, `sys_err` değiştiğinde veya her 20 pakette bir, 54 B zarf).
2. **Tespit Kuyruğu ve Tekrarlar:** En fazla 8 tespit (`MAX_DET_QUEUE = 8`). Her tespit `REP=0` (hemen), `REP=1` (+10 s), `REP=2` (+25 s) olarak 3 kez gönderilir. Yeni bir tespitin ilk yayını (`REP=0`) daima eski tespitlerin tekrarlarından önce gelir.
3. **Duty-Cycle Defteri (`tkn/ledger.py`):**
   - Toplam saatlik sınır: **36.0 s** (`P0` için tam 36.0 s; `P1`/`P2` için %75 = **27.0 s**, kalan **9.0 s** yalnızca `P0` rezervi).
   - Defter dosyası yoksa veya bozuksa güvenli başlangıç olarak **18.0 s** harcanmış varsayılır (`MISSING_LEDGER_ASSUMED_S`).
   - Her `SENT` sonrası atomik (`fsync` + `os.replace`) diske yazılır; `boot_id` ile sistem saatindeki kaymalara karşı korunur.
4. **Son Savunma Hattı (`UartWriter` & `TxGate`):**
   - `field` profilinde açılışta `DISARMED` → **0 bayt** yayın.
   - `min_gap_s = 5.0 s` altındaki ardışık yayınlar reddedilir (`DEFER_MIN_GAP`).
   - Art arda 3 `OSError` / `write_timeout` → `TxGate.LOCKED` (yalnızca `tkn-ctl unlock` ile açılır).

---

## 8. Alıcı Durum Makinesi ve Replay Koruması (`tkn/yki.py`)

1. **Dış Katman (`MavlinkDeframer`):** `0xFD` arar, CRC-16 doğrular, `MSGID == 50010` ve `SYSID == 1` kontrolü yapar, `rssi_trailer=True` ise CRC sonrasındaki 1 baytı dBm olarak okur.
2. **İç Katman (`ReceiverEngine`):**
   - Durumlar: `HUNT` → `HDR` (9 B) → `BODY` (`LEN + 16 B`) → `VERIFY` → `RESYNC` (hata hâlinde `SYNC`'ten 1 bayt kayarak yeniden eşzamanlama).
   - Tampon taşması: `> 512 B` → `BUF_OVERFLOW`.
   - Gövde zaman aşımı: Başlıktan sonra `> 200 ms` gövde tamamlanmazsa `BODY_TIMEOUT`.
3. **Kalıcı Replay Penceresi (`ReplayWindow`):**
   - Yalnızca AEAD doğrulaması **geçtikten sonra** güncellenir (sahte paketler pencereyi bozamaz).
   - `session < current` → `OLD_SESSION`; `session > current` → `OK_NEW_SESSION`; aynı oturumda 64-bit kayan pencere ile `DUPLICATE`, `TOO_OLD`, `OK_OOO` ayrımı yapılır ve `replay.json` atomik kaydedilir.
4. **Çakışma Tespiti (`DET_CONFLICT`):** Aynı `det_id` farklı koordinatla gelirse olayda `"det_conflict": true` işaretlenir.

---

## 9. Raspberry Pi 5 Donanım Sınırları ve Dağıtım

| Kaynak | Sınır / Uygulama |
|---|---|
| Süreç Mimarisi | `tkn-uav` tek Python süreci + 3 iş parçacığı (**~55–65 MB RSS**) |
| Bellek Limiti | systemd cgroup v2: `MemoryHigh=180M`, `MemoryMax=256M`, `OOMScoreAdjust=-200` |
| CPU Limiti | `CPUQuota=50%`, `CPUAffinity=0 1` (çekirdek `2-3` görüntü işleme için serbest) |
| Görev / İş Parçacığı | `TasksMax=32` |
| SD Kart Koruması | Dönen JSONL log (`2 MiB × 3 yedek` ≈ maks. 8 MiB); `ProtectSystem=strict`, yalnızca `/var/lib/tkn` ve `/run/tkn` yazılabilir |
| Dağıtım Betikleri | `deploy/transfer_to_pi.sh` (Ubuntu → Pi `rsync`), `deploy/install_pi5.sh` (Pi 5 kurulum), `deploy/tkn-uav.service`, `config.pi5.toml`, `config.yki.toml` |

---

## 10. Referans Test Vektörleri (`tests/test_tkn_v13.py` & `tests/test_tkn_v14_mavlink.py`)

- **Test PSK:** `000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f`
- **Tespitsiz `STATE` (29 B düz metin, `SESSION=1`, `CTR=1`):**
  - Düz metin: `6b1fda4017cd5a701395fe0803550145ff6a6978073a04028a6c4e0000`
  - Zarf başlığı (9 B): `a51d21000100000001` → Toplam TKN zarfı `54 B` → MAVLink `TKN_SECURE` `≤ 67 B`
- **Tespitli `STATE` (43 B düz metin, `SESSION=1`, `CTR=2`):**
  - Ek tespit bloğu (14 B): `17cd76c213961384015701040c04`
  - Zarf başlığı (9 B): `a52b21000100000002` → Toplam TKN zarfı `68 B` → MAVLink `TKN_SECURE` `≤ 81 B`
- **Doğrulama:** `uv run pytest -v` ile 21/21 otomatik kabul, güvenlik, fuzz, replay, E22 RSSI ve canlı `socat` uçtan uca testleri geçmektedir.
