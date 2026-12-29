"""Press condition from telemetry: a health index, its dominant indicator, and a debounced band.

The index is 100 at or below the normal limits and 0 at the alarm limits, taking
the worse of vibration and temperature. Vibration limits follow the ISO 10816-3
zones for medium machines on rigid foundations (2.8 mm/s ends zone B; 7.1 mm/s is
the top of zone C). The band needs two consecutive readings to change, and moving
back to a better band needs the index a further 5 points clear of the boundary,
so noise near a boundary does not flap the band.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from twinloop.timeutil import iso

VIBRATION_MM_S = (2.8, 7.1)
TEMPERATURE_C = (75.0, 95.0)
HEALTHY_FLOOR = 60.0
WATCH_FLOOR = 25.0
HYSTERESIS = 5.0
CONFIRMATIONS = 2
BANDS = ("healthy", "watch", "act")
READINGS = ("vibration_mm_s", "temperature_c", "motor_current_a", "rpm", "strokes_per_min")


def _score(value: float, normal: float, alarm: float) -> float:
    """0 at or below normal, 1 at or above alarm, linear between."""
    return min(1.0, max(0.0, (value - normal) / (alarm - normal)))


def health(readings: dict[str, float]) -> tuple[float, str]:
    vibration = _score(readings["vibration_mm_s"], *VIBRATION_MM_S)
    temperature = _score(readings["temperature_c"], *TEMPERATURE_C)
    indicator = "vibration" if vibration >= temperature else "temperature"
    return round(100.0 * (1.0 - max(vibration, temperature)), 1), indicator


def _band_for(index: float, margin: float = 0.0) -> str:
    if index >= HEALTHY_FLOOR + margin:
        return "healthy"
    if index >= WATCH_FLOOR + margin:
        return "watch"
    return "act"


def candidate_band(index: float, current: str) -> str:
    """The band this reading points to, with hysteresis on the way back up."""
    plain = _band_for(index)
    if BANDS.index(plain) >= BANDS.index(current):
        return plain
    recovered = _band_for(index, HYSTERESIS)
    return recovered if BANDS.index(recovered) < BANDS.index(current) else current


def update(
    condition: dict[str, Any] | None,
    readings: dict[str, float],
    timestamp: datetime,
    sequence: int,
    derate: float,
) -> dict[str, Any]:
    previous = condition or {}
    index, indicator = health(readings)
    band = previous.get("band") or "healthy"
    candidate = candidate_band(index, band)
    pending_band, pending_count = None, 0
    if candidate != band:
        pending_count = previous.get("pendingCount", 0) + 1 if previous.get("pendingBand") == candidate else 1
        if pending_count >= CONFIRMATIONS:
            band, pending_count = candidate, 0
        else:
            pending_band = candidate
    since = previous.get("since")
    if band == "healthy":
        since = None
    elif since is None:
        since = iso(timestamp)
    return {
        "healthIndex": index,
        "band": band,
        "indicator": indicator,
        "since": since,
        "pendingBand": pending_band,
        "pendingCount": pending_count,
        "lastTelemetry": iso(timestamp),
        "sequence": sequence,
        "derate": round(derate, 3),
        "readings": {name: float(readings[name]) for name in READINGS if name in readings},
    }
