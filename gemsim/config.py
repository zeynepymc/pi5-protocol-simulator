"""Tum sayilar tek yerde. Modul etiketi dogrulaninca SADECE burasi guncellenir.

NOT: Radyo degerleri (min_interval_s, air_rate_bps, max_packet_bytes vb.)
E22-900T22S VARSAYIMINA dayanir, modül etiketinden dogrulanmadi (TASLAK).
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    # --- Uretici / kuyruk ---
    batch_size: int = 10          # API istegi basina kayit
    queue_max: int = 100          # kuyruk ust siniri (Pi 5 bellek korumasi)
    low_watermark: int = 2        # kuyruk bu seviyeye inince yeni istek at

    # --- Zaman ---
    interval_s: float = 22.0      # hedef gonderim araligi (sanal saniye)
    min_interval_s: float = 20.0  # SERT KILIT: bundan once ikinci paket cikmaz
    max_age_s: float = 120.0      # bundan eski kayit "stale"
    ts_future_horizon_s: float = 300.0  # kayit zamani bu kadar ileride olabilir

    # --- Radyo & Paket Butcesi (TASLAK - E22-900T22S varsayimi) ---
    air_rate_bps: int = 2400            # 2.4 kbps hava hizi (~300 B/s)
    max_packet_bytes: int = 60          # SERT KILIT: MAVLink v2 paket ust butcesi (hedef ~60 B)
    module_max_packet_bytes: int = 240  # E22-900T22S tek paket donanim ust siniri
    duty_cycle_limit: float = 0.01      # %1 gorev cevrimi varsayimi (TASLAK)
    lora_buffer_bytes: int = 512        # sanal E22 modulu seri tampon kapasitesi (TASLAK)

    # --- ZeroMQ ic hatti (Pi ici surecler arasi) ---
    zmq_hwm: int = 20                   # soket basi kuyruk siniri (RAM sismesini engeller)

    # --- Seri port / MAVLink v2 ---
    serial_baud: int = 9600             # UART baud hizi (E22 varsayilan 9600)
    tx_sys_id: int = 1                  # MAVLink sistem kimligi (TASLAK)
    tx_comp_id: int = 1                 # MAVLink bilesen kimligi (TASLAK)

    # --- Pi 5 taklit sinirlari ---
    mem_mb: int = 1024                  # surec basi adres alani tavani (RLIMIT_AS)
    cpus: int = 2                       # kullanilabilir cekirdek sayisi
    log_max_bytes: int = 2 * 1024 * 1024  # SD kart korumasi: 2 MB donen log siniri
    log_backup_count: int = 3
