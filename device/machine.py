"""A simulated press: wear builds up, shows in vibration or temperature, and slows when derated."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import ClassVar

MIN_INTERVAL_MS = 1_000
MAX_INTERVAL_MS = 3_600_000
FAULT_MODES = ("bearing", "cooling")
NOMINAL_STROKES_PER_MIN = 30.0
BASE_WEAR_RATE = 0.25


@dataclass
class MachineState:
    interval_ms: int = 60_000
    wear: float = 0.0
    fault: str = "bearing"
    wear_rate: float = BASE_WEAR_RATE
    derate: float = 0.0


class MachineSimulator:
    """Correlated telemetry for one press.

    ``fault`` decides where wear shows: a failing bearing raises vibration, a failing
    cooling circuit raises temperature. Running derated slows the wear, which is the
    point of a derate advisory: buy time until the planned stop.
    """

    BASELINE: ClassVar[dict[str, float]] = {
        "temperature_c": 65.0,
        "vibration_mm_s": 2.5,
        "motor_current_a": 12.0,
        "rpm": 1500.0,
    }
    WEAR_PER_STEP = 0.002
    EFFECTS: ClassVar[dict[str, dict[str, float]]] = {
        "bearing": {"vibration_mm_s": 6.0, "temperature_c": 5.0, "motor_current_a": 2.0, "rpm": -60.0},
        "cooling": {"vibration_mm_s": 0.8, "temperature_c": 40.0, "motor_current_a": 1.0, "rpm": -20.0},
    }

    def __init__(self, state: MachineState, rng: random.Random | None = None) -> None:
        if state.fault not in FAULT_MODES:
            raise ValueError(f"fault must be one of {FAULT_MODES}")
        if state.wear_rate < 0:
            raise ValueError("wear_rate must not be negative")
        self._state = state
        self._rng = rng or random.Random()

    @property
    def state(self) -> MachineState:
        return self._state

    def step(self) -> None:
        slowdown = max(0.0, 1.0 - 2.5 * self._state.derate)
        increment = self._rng.uniform(0.0, self.WEAR_PER_STEP) * self._state.wear_rate * slowdown
        self._state.wear = min(1.0, self._state.wear + increment)

    def read(self) -> dict[str, float]:
        wear, noise = self._state.wear, self._rng.gauss
        effect = self.EFFECTS[self._state.fault]
        load = 1.0 - self._state.derate
        return {
            "temperature_c": round(
                self.BASELINE["temperature_c"]
                + wear * effect["temperature_c"]
                - 4.0 * self._state.derate
                + noise(0, 0.6),
                2,
            ),
            "vibration_mm_s": round(
                self.BASELINE["vibration_mm_s"] + wear * effect["vibration_mm_s"] + noise(0, 0.15), 3
            ),
            "motor_current_a": round(
                self.BASELINE["motor_current_a"] * load + wear * effect["motor_current_a"] + noise(0, 0.3), 2
            ),
            "rpm": round(self.BASELINE["rpm"] + wear * effect["rpm"] + noise(0, 10), 1),
            "strokes_per_min": round(NOMINAL_STROKES_PER_MIN * load + noise(0, 0.2), 2),
        }

    def maintain(self) -> None:
        """The technician fixes the cause: wear is reset and the press wears at the normal rate again."""
        self._state.wear = 0.0
        self._state.wear_rate = BASE_WEAR_RATE

    def set_derate(self, derate: float) -> None:
        if not 0.0 <= derate < 1.0:
            raise ValueError("derate must be in [0, 1)")
        self._state.derate = derate
