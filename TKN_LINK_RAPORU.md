# TKN-Link v1.2 — Faz 1 (`Ubuntu + socat`) Sistem Mimarisi ve Test Sonuç Raporu

**Tarih:** 14 Aralık 2026  
**Protokol:** TKN-Link v1.2 (`VER = 1`, MAVLink v2 ID `50000 / 50001`, ChaCha20-Poly1305 16 B tag)  
**Ortam:** Ubuntu Linux, Python 3.14.4 (`uv`), `socat` sanal seri port (`/tmp/tkn_tx <-> /tmp/tkn_rx`)

---

## 1. Sistemin Genel Mimarisi

Bu sistem, Raspberry Pi 5 üzerindeki görev bilgisayarı yazılımını, şifreli hava hattını ve YKİ alıcısını donanım olmadan Ubuntu üzerinde uçtan uca simüle eder.

```mermaid
flowchart LR
    G["Gemini API (gemini-3.5-flash-lite) / yedek_veri"] --> P["tkn-producer + tkn-guard\n(D-01..D-11 + AGL 120m)"]
    P -->|"ZeroMQ PUB\n(tkn-bus XSUB/XPUB)"| PK["tkn-packager\n(telem.state: CONFLATE=1\nvision.detection: CONFLATE=0)"]
    PK -->|"Zamanlayici + Kalici Defter\n(P0 %25 rezerv, +10/+25 sn tekrar)"| UW["uart_writer\n(4 kuralli son savunma hatti)"]
    UW -->|"pyserial (/tmp/tkn_tx)"| SC["socat PTY Koprusu"]
    SC -->|"pyserial (/tmp/tkn_rx)"| YKI["YKI Alicisi\n(HUNT/HDR/BODY/RESYNC + 64 replay + old_time)"]
    YKI --> TUI["Salt Okunur Canli YKI TUI\n(+ JSONL donen log)"]
```

### Süreç ve Katman Ayrımı
1. **`tkn-bus` (`tkn/bus.py`):** `ipc:///tmp/tkn/xsub` ve `ipc:///tmp/tkn/xpub` üzerinde çalışan ZeroMQ `XSUB/XPUB` olay yolu. Tek çerçeveli `"<konu> <UTF-8 JSON>"` mesajları taşır (`HWM = 100`).
2. **`tkn-producer` + `tkn-guard` (`tkn/producer.py`, `tkn/guard.py`):**
   - `RealTknGemini`, `GEMINI_API_KEY` ve `GEMINI_MODEL` ortam değişkenleriyle sentetik uçuş/hedef verisi çeker; hata (`503`, `429`, `404`, ağ kesintisi) veya bozuk JSON durumunda otomatik olarak dairesel **`yedek_veri`** (`flags.source = 1`) moduna geçer.
   - `TelemetryGuard`, `D-01..D-11` kurallarını (eksik/yanlış tip, `v != 1`, `NaN/Inf`, fiziksel aralıklar, geri/ileri zaman, monotonik bayatlık, `src` kontrolü) uygular ve `alt_rel_m > 120 m` için `WARN:AGL_120M` uyarısı üretir.
3. **`tkn-packager` + `uart_writer` (`tkn/scheduler.py`, `tkn/ledger.py`, `tkn/uart.py`):**
   - Paketleyici `telem.state` için **`ZMQ_CONFLATE = 1`** (`latest-wins`), `vision.detection` için **`ZMQ_CONFLATE = 0`** (tespitler ezilmeden `DetectionQueue`'ya girer) kullanır.
   - `TknScheduler`, `P0` (tespit olayı + `+10/+25 sn` tekrarlar) > `P1` (60 sn düzenli `TKN_STATE`) > `P2` (`TKN_HEALTH`) önceliklerini işletir.
   - `PersistentLedger`, saatlik `%1` (36 sn) bütçeyi (`P1/P2 <= 27 sn`, `P0 <= 36 sn`) kalıcı `./sim_state/ledger` dosyasında tutar; dosya yoksa/bozuksa `18.0 sn` (`0.5 × 36 s`) varsayar.
   - `next_session`, `./sim_state/session` sayacını her açılışta atomik olarak 1 artırır.
   - `UartWriter` (son savunma hattı), zamanlayıcıdan bağımsız olarak 4 kuralı zorlar: `zarf <= 128 B`, `min_gap_s >= 5 sn`, `kalici defter <= 36 sn`, `tx_gate == ARMED` (`field` profilinde `tkn-ctl arm` ile açılır).
4. **YKİ Alıcısı (`tkn/yki.py`):**
   - `HUNT -> HDR -> BODY -> VERIFY / RESYNC` bayt akışı ayrıştırıcısı (en fazla 512 B tampon, 200 ms baytlar arası zaman aşımı, başarısız `0xA5`'ten 1 bayt sonrasına dönüş).
   - **Önce doğrula, sonra ayrıştır:** `ChaCha20-Poly1305` (16 B tag) ve `HKDF-SHA256` oturum anahtarı (`K_s`) doğrulanmadan replay penceresi güncellenmez.
   - Kalıcı 64 girişli kayan replay penceresi (`./sim_state/replay.json`) ve saat senkronken `> 120 sn` eski zarflar için `old_time` reddi uygular.

---

## 2. Güvenli Zarf ve MAVLink v2 Paket Yapısı

- **MAVLink v2 (`tkn/mavlink/tkn.xml`, `tkn/codec.py`):**
  - `TKN_STATE` (`ID = 50000`, `CRC_EXTRA = 100`): Tespitsiz 36 B MAVLink → **61 B zarf**; tespitli 48 B MAVLink → **73 B zarf**.
  - `TKN_HEALTH` (`ID = 50001`, `CRC_EXTRA = 219`): 32 B MAVLink → **57 B zarf** (`queue_len=0` iken MAVLink v2 zero-trimming ile **56 B**).
- **Airtime Modeli (`v1.2`):** `0.15 + (bayt × 8 / 2400) × 1.25`:
  - 57 B → `0.388 s`, 61 B → `0.404 s`, 73 B → `0.454 s`.

---

## 3. Otomatik Kabul Testi Sonuçları ve Spesifikasyon Matrisi

Varsayılan test koşusu (`/home/zeynep/.local/bin/uv run pytest -m "not slow" -q`): **`49 passed, 1 deselected in 7.17s`** (`1 deselected`: `T-S06` 10⁶ iterasyon fuzz testi, `uv run pytest -m slow` ile ayrıca çalıştırılır).

### Spesifikasyon Test ID Kapsam Tablosu

| Test ID | Konu | Durum | Kanıt / Not |
| --- | --- | --- | --- |
| **Ek A** | 61 B / 73 B / 57 B referans zarflar + 12. bayt bit çevirme | **Geçti** | `test_ek_a_vectors_and_tamper_invalid_tag` (bit-birebir eşleşme + `InvalidTag`) |
| **S-01..S-04** | Normal uçuş, hedef tespiti (+10/+25 sn), çoklu tespit, yedek veri | **Geçti** | `test_p0_reserve_and_detection_queue`, `test_guard_rules_and_socat_end_to_end`, canlı `Oturum 6` |
| **S-05** | Sırasız paket (CTR 10, 12, 11) | **Geçti** | `test_s05_out_of_order_gap_decrement_and_no_state_overwrite` (`gap_lost` 1→0, `ooo=1`, `last_state` ezilmedi) |
| **S-07** | Bayat veri (gönderici `validity=1`, alıcı >20 sn, `clk_sync_ok=False`) | **Geçti** | `test_s07_stale_sender_validity_and_receiver_clock_sync` |
| **S-08** | Aralık dışı veri (normal blok, test enjeksiyonu, `field` D-11 kilidi) | **Geçti** | `test_s08_out_of_range_normal_test_and_d11_field_lock` |
| **T-S01** | 57 / 61 / 73 B zarfların tüm bitlerini çevirme + `RESYNC` | **Geçti** | `test_ts01_full_bit_flip_all_three_envelopes_and_resync` (1.528 bit tek tek test edildi) |
| **T-S06** | Fuzz testi (3 girdi sınıfı, sıfır yanlış kabul, `tracemalloc` sabit bellek) | **Duman geçti / 10⁶ `-m slow`** | `test_ts06_fuzz_smoke` geçti; tam 10⁶ için `uv run pytest -m slow` |
| **T-S07** | `LEN` sınırları (0, 12, 13, 103, 104, 255) ve `D-09` | **Geçti** | `test_ts07_len_boundaries_and_d09` |
| **T-R01** | Yedek veriye geçiş + 2 ardışık başarıyla canlıya dönüş + `err_flags` (`0x6` / `0x4`) | **Birim geçti / Canlı koşu (Adım 5-B)** | `test_step4_err_flags_0x6_vs_0x4_and_two_success_recovery` |
| **T-R02** | Süreç çökmesi (`kill -9`) ve yeniden başlama | **Kısmen geçti / Canlı koşu (Adım 5-C)** | `test_tr06_power_cut_session_atomicity_and_kill9` (`session` atomikliği doğrulandı) |
| **T-R04** | Pi 5 üzerinde 1 saatlik kaynak ve ısı testi | **Faz 2 (donanım bekliyor)** | Ubuntu `RLIMIT_AS` + RSS ölçümü `170.91 MB` |
| **T-R05** | `DISARMED` iken UART hattında sıfır bayt (mantık analizörü) | **Yazılım geçti / Faz 2 donanım** | `test_field_arm_uart_writer_and_conflate` |
| **T-R06** | Güç kesintisi simülasyonu (`fsync`/`os.replace` hatası + `kill -9`) | **Sanal ortamda geçti** | `test_tr06_power_cut_session_atomicity_and_kill9` (gerçek elektrik kesintisi Faz 2 SD kart) |
| **T-A01** | AUX piniyle gerçek `airtime_fixed_s` ve `airtime_k` ölçümü | **Faz 2 (donanım bekliyor)** | E22-900T22S + `gpiod` / mantık analizörü gerekli |
| **T-A02** | 24 saatlik olay yükünde kayan 1 saatlik pencere ≤ 36 sn | **Sanal saatle geçti** | `test_ta02_24_hour_virtual_clock_and_ta03_p0_storm` (gerçek 24 saat Faz 2) |
| **T-A03** | P0 tespit fırtınası (100 ardışık tespit) | **Geçti** | `test_ta02_24_hour_virtual_clock_and_ta03_p0_storm` (`det_queue <= 8`, `ERR_DET_OVERFLOW`, ≤ 36 sn) |
| **Defter & Replay** | 18 sn sönümleme, bozuk JSON/NaN, 2 dk kapalı kalma, geri giden saat, kalıcı `replay.json`, `old_time` | **Geçti** | `test_step4_ledger_decay_corrupt_downtime_and_clock_jump_back`, `test_yki_persistent_replay_and_old_time` |

---

## 4. Canlı Terminal Çıktılarının Analizi

### A. İlk Canlı Çalıştırmalar (`yedek_veri` ve Hata Yönetimi)
1. **`gemini-3.5-flash-lite` geçici `503 UNAVAILABLE`:**
   - Google sunucusundaki geçici yoğunluk nedeniyle `ServerError: 503 UNAVAILABLE` alındığında sistem durmadı; `[tkn gemini hata]` günlüğünü anahtarsız basıp otomatik olarak `yedek_veri` (`err=0x4` = `ERR_BACKUP_ACTIVE`) moduna geçti.
   - YKİ ekranında `02/0001..0003` (`HEALTH 56 B`, `STATE 61 B`) paketleri `[YEDEK VERI]` etiketiyle çözüldü (`tag_fail:0`, `resync:0`).
2. **`gemini-2.5-flash` `404 NOT_FOUND`:**
   - Model denemesinde API `404` döndürünce sistem yine kesintisiz `yedek_veri` ile akışı sürdürdü (`05/0001..0004`, `rx_ok: 4`, `producer_last_error` alanında hata nedeni açıkça raporlandı).

### B. Başarılı Gerçek Gemini + Hedef Tespiti Çıktısı (`Oturum: 6`, `--real --scenario target --count 4 --speed 20`)
`gemini-3.5-flash-lite` ile alınan canlı çıktı:
- **Gelen Paketler (`rx_ok: 4`, `gap_lost: 0`, `tag_fail: 0`, `resync: 0`):**
  - `06/0001` | `TKN_HEALTH` | `56 B` | `up=64 s`, `air=8742 ms`, `err=0x0`
  - `06/0002` | `TKN_STATE` | `73 B` | `src=gemini_canli` | `39.93200, 32.85700`, `75.4 m` | **`HEDEF#1`** (P0 ilk yayın)
  - `06/0003` | `TKN_STATE` | `73 B` | `src=gemini_canli` | `39.97200, 32.89600`, `90.0 m` | **`HEDEF#2`** (P0 ilk yayın — çoklu tespit ezilmedi)
  - `06/0004` | `TKN_STATE` | `73 B` | `src=gemini_canli` | `39.97200, 32.89600`, `90.0 m` | **`HEDEF#1` (P0 tekrarı)**
- **YKİ Sayaçları:** `det_unique_rx: 2`, `det_repeat_rx: 1`, `stale: 0`, `range_inv: 0`, `mav_bad: 0`.
- **Pi 5 Kaynak Kullanımı (`cpus: 2`, `mem_cap: 512 MB`):**
  - `producer`: `77.69 MB` | `packager`: `47.12 MB` | `yki`: `46.10 MB`
  - **Toplam Tepe RAM:** **`170.91 MB`** (`256 MB` / `512 MB` sınırlarının çok altında).

### C. Gerçek Zamanlı Canlı Doğrulama — Adım 5 Koşu A (`--real --scenario multi_target --count 7 --speed 1`, `Oturum: 18`)
**Log dosyası:** `docs/kosu_a_realtime.jsonl` (7 olay satırı)

| SESS/CTR | Zaman | Tip | Bayt | Kaynak | Uçak Konum / İrtifa | Hedef Konumu | Doğrulanan Kural |
| --- | --- | --- | ---: | --- | --- | --- | --- |
| `18/0001` | `15:31:13` | `STATE` | 72 B | `gemini_canli` | `39.86300, 32.79100` (`55.2 m`) | `#1 39.86500, 32.79500` | P0 ilk yayın (`#1`) |
| `18/0002` | `15:31:18` | `STATE` | 73 B | `gemini_canli` | `39.92700, 32.84700` (`80.0 m`) | `#2 39.90400, 32.83000` | `min_gap_s = 5 sn` + P0 ilk yayın (`#2`) |
| `18/0003` | `15:31:24` | `STATE` | 73 B | `yedek_veri` | `39.90048, 32.80598` (`85.0 m`) | `#1 39.86500, 32.79500` | `#1` P0 tekrarı (`+10 sn` ofseti) + `503` sonrası kesintisiz yedek geçişi |
| `18/0004` | `15:31:29` | `STATE` | 73 B | `yedek_veri` | `39.90277, 32.80532` (`85.0 m`) | `#2 39.90400, 32.83000` | `#2` P0 tekrarı (`+10 sn` ofseti) |
| `18/0005` | `15:31:34` | `HEALTH` | 57 B | `pi5` | `up=23 s`, `air=23254 ms` | `err=0x6` | `err_flags` değişiminde otomatik `TKN_HEALTH` (`0x6` = Gemini hata + yedek) |
| `18/0006` | `15:31:39` | `STATE` | 73 B | `yedek_veri` | `39.90575, 32.80172` (`85.0 m`) | `#1 39.86500, 32.79500` | `#1` 3. ve son P0 tekrarı (`+25 sn` ofseti) |
| `18/0007` | `15:31:44` | `STATE` | 73 B | `yedek_veri` | `39.90596, 32.79935` (`85.0 m`) | `#2 39.90400, 32.83000` | `#2` 3. ve son P0 tekrarı (`+25 sn` ofseti), kuyruk boşaldı (`det_queue_len=0`) |

- **Özet Sayaçlar:** `rx_ok: 7`, `det_unique_rx: 2`, `det_repeat_rx: 4`, `stale: 0`, `gap_lost: 0`, `dup: 0`, `tag_fail: 0`, `resync: 0`.
- **Kaynak Kullanımı:** `producer: 77.83 MB`, `packager: 47.48 MB`, `yki: 46.28 MB`, **Toplam Tepe RAM: `171.59 MB`**.

