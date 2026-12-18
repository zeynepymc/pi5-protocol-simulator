"""TASLAK kayit ve paket semasi. Kesin protokol kurallari gelince SADECE burasi degisir.

Gemini'den gelen kayit: zaman, konum, irtifa, hiz, hedef bayragi.
'seq' (sira no) ve 'backup' (yedek veri) alanlarini API degil Pi tarafi ekler.

MAVLink v2 kompakt ikili alanlar (TASLAK - UAV_SIM_TELEMETRY msgid=50001):
  - ts_ms     : uint64 (8 B) -> epoch milisaniye
  - seq       : uint32 (4 B) -> Pi artan sira numarasi
  - lat_e7    : int32  (4 B) -> derece * 1e7
  - lon_e7    : int32  (4 B) -> derece * 1e7
  - alt_cm    : int32  (4 B) -> metre * 100
  - speed_cms : uint16 (2 B) -> m/s * 100
  - flags     : uint8  (1 B) -> bit0=target, bit1=backup, bit2=fault_injected
  Toplam payload: 27 bayt + 12 bayt MAVLink v2 baslik/CRC = en fazla 39 bayt.
"""
from pydantic import BaseModel, ConfigDict, Field

# TASLAK bayrak bitleri (MAVLink v2 UAV_SIM_TELEMETRY.flags)
FLAG_TARGET = 1 << 0
FLAG_BACKUP = 1 << 1
FLAG_FAULT_INJECTED = 1 << 2

# TASLAK fiziksel sinir sabitleri (validator ve alici denetimi ortak kullanir)
LAT_RANGE = (-90.0, 90.0)
LON_RANGE = (-180.0, 180.0)
ALT_M_RANGE = (-100.0, 10000.0)
SPEED_MS_RANGE = (0.0, 100.0)


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ts: float                                                   # epoch saniye (TASLAK)
    lat: float = Field(ge=LAT_RANGE[0], le=LAT_RANGE[1])
    lon: float = Field(ge=LON_RANGE[0], le=LON_RANGE[1])
    alt_m: float = Field(ge=ALT_M_RANGE[0], le=ALT_M_RANGE[1])  # TASLAK aralik
    speed_ms: float = Field(ge=SPEED_MS_RANGE[0], le=SPEED_MS_RANGE[1])  # TASLAK aralik
    target: bool = False
