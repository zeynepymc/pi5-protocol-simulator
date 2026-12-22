# pisim — Geliştirme ve Güvenlik Kuralları

## Ortam ve Yapı
- **Çalışma zamanı:** Python 3.11+ (`uv` paket yöneticisi)
- **Klasörler:** `gemsim/` (kaynak kod), `tests/` (otomatik testler)
- **Sistem aracı:** `socat` (Ubuntu sanal seri port için)
- **Test komutu:** `uv run pytest -q`

## Mimari
`Gemini (sahte/gerçek) → denetim/kuyruk → ZeroMQ (HWM sınırlı) → MAVLink v2 → socat sanal UART / LoRa → Alıcı & salt okunur TUI`

## Sert Güvenlik ve Çalışma Kuralları
1. **API anahtarı:** `GEMINI_API_KEY` asla koda, loga, Git'e veya sohbete yazılmaz; yalnızca terminalde `read -s GEMINI_API_KEY && export GEMINI_API_KEY` ile tanımlanır. `GEMINI_MODEL` da ortam değişkeninden okunur.
2. **Tek yerde ayar:** Radyo, paket bütçesi ve kuyruk sayıları yalnızca `gemsim/config.py` içindedir. Doğrulanmamış radyo/protokol alanları `TASLAK` etiketlidir.
3. **Sert kilitler:**
   - Gönderim aralığı kilidi (`min_interval_s = 20.0` sn) atlanamaz.
   - Paket boyutu kilidi (`max_packet_bytes = 60` B, modül sınırı `240` B) atlanamaz.
   - Kuyruklar ve ZeroMQ soketleri (`queue_max = 100`, `zmq_hwm = 20`) sınırlıdır.
   - Denetimden geçmeyen (normal modda) veya boyutu aşan kayıt ne ZeroMQ'ya ne seri porta gider.
4. **Güvenli hata davranışı:** API hatası sistemi durdurmaz; `backup=True` yedek rotaya düşülür.
5. **Salt okunur demo:** Demo arayüz uçağı kontrol etmez, alıcıdan seri porta komut gönderilmez.
6. **Pi 5 sınırları:** Her süreç `apply_limits(1024 MB, 2 CPU)` uygular ve toplam RSS `1024 MB` altında kalır; alıcı logları `RotatingFileHandler` ile sınırlıdır.
7. **Varsayım kuralı:** Kesin kural verilmeyen her nokta `TASLAK` / varsayım olarak açıkça belirtilir.
