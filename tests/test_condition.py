from datetime import timedelta

import pytest

from twinloop import condition
from twinloop.timeutil import iso

from .fakes import T0, readings


def run(values, start=None):
    state = start
    for index, (vibration, temperature) in enumerate(values):
        state = condition.update(state, readings(vibration, temperature), T0 + timedelta(minutes=index), index + 1, 0.0)
    return state


def test_health_is_100_at_normal_and_0_at_the_alarm_limit():
    assert condition.health(readings(2.5, 65.0)) == (100.0, "vibration")
    assert condition.health(readings(7.1, 65.0))[0] == 0.0
    assert condition.health(readings(2.5, 95.0)) == (0.0, "temperature")
    index, indicator = condition.health(readings(4.95, 80.0))
    assert indicator == "vibration" and index == pytest.approx(50.0, abs=0.1)


def test_band_changes_after_two_consecutive_readings():
    state = run([(2.5, 65.0), (5.0, 65.0)])
    assert state["band"] == "healthy" and state["pendingBand"] == "watch" and state["pendingCount"] == 1
    state = run([(5.0, 65.0)], state)
    assert state["band"] == "watch" and state["pendingBand"] is None


def test_a_single_spike_does_not_change_the_band():
    state = run([(2.5, 65.0), (6.9, 65.0), (2.5, 65.0), (2.6, 65.0)])
    assert state["band"] == "healthy" and state["pendingCount"] == 0


def test_recovery_needs_the_hysteresis_margin():
    state = run([(5.0, 65.0)] * 2)
    assert state["band"] == "watch"
    just_healthy = 2.8 + (1 - 0.62) * 4.3  # index 62: above 60, not above 65
    state = run([(just_healthy, 65.0)] * 3, state)
    assert state["band"] == "watch"
    state = run([(2.5, 65.0)] * 2, state)
    assert state["band"] == "healthy"


def test_since_marks_when_the_press_left_healthy_and_survives_escalation():
    state = run([(5.0, 65.0)] * 2)
    since = state["since"]
    assert since == iso(T0 + timedelta(minutes=1))
    state = run([(6.8, 65.0)] * 2, state)
    assert state["band"] == "act" and state["since"] == since
    state = run([(2.5, 65.0)] * 2, state)
    assert state["band"] == "healthy" and state["since"] is None


def test_condition_records_readings_derate_and_time():
    state = condition.update(None, readings(3.0, 70.0, derate=0.2), T0, 42, 0.2)
    assert state["sequence"] == 42 and state["derate"] == 0.2
    assert state["lastTelemetry"] == "2026-11-24T09:00:00.000Z"
    assert set(state["readings"]) == set(condition.READINGS)
