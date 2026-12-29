from collections import Counter
from datetime import timedelta

import pytest

from twinloop.engine import ACT_DERATE, advisory_id, available, decide, line_status
from twinloop.models import PRESS
from twinloop.store import Twin
from twinloop.timeutil import iso

from .fakes import SITE, T0

STOREROOM = {
    "stock": {"bearing-kit": 1, "coolant-pump": 0},
    "leadTimeDays": {"bearing-kit": 3, "coolant-pump": 5},
    "kitFor": {"bearing": "bearing-kit", "cooling": "coolant-pump"},
}


def press(press_id="press-02", band="healthy", indicator="vibration", criticality="medium", seen=T0, **extra):
    condition = {
        "band": band,
        "indicator": indicator,
        "healthIndex": {"healthy": 95.0, "watch": 45.0, "act": 10.0}[band],
        "since": None if band == "healthy" else iso(T0 - timedelta(minutes=5)),
        "lastTelemetry": iso(seen),
    }
    return Twin(press_id, SITE, PRESS, {"criticality": criticality, "condition": condition, **extra})


def healthy_siblings(count=2):
    return [press(f"press-1{i}") for i in range(count)]


def run(subject, siblings=None, minimum=2, storeroom=STOREROOM, reserved=None, now=T0):
    return decide(
        subject,
        siblings=healthy_siblings() if siblings is None else siblings,
        minimum=minimum,
        storeroom=storeroom,
        reserved_elsewhere=Counter(reserved or {}),
        now=now,
    )


def test_a_healthy_press_needs_nothing():
    assert run(press()).kind == "none"


def test_watch_band_issues_a_planned_advisory_with_a_reserved_kit():
    decision = run(press(band="watch"))
    advisory = decision.advisory
    assert decision.kind == "issue"
    assert advisory["priority"] == "P3" and advisory["derate"] == 0.0
    assert advisory["faultMode"] == "bearing" and advisory["kit"] == "bearing-kit" and advisory["parts"] == "reserved"
    assert advisory["dueBy"] == iso(T0 + timedelta(hours=72)) and advisory["revision"] == 1
    assert advisory["id"] == "adv-press-02-20261124T085500"
    assert advisory["action"] == "Replace the main bearing on press-02 within 72 h; bearing-kit reserved."


def test_act_band_adds_a_derate_and_a_shorter_window():
    advisory = run(press(band="act")).advisory
    assert advisory["priority"] == "P2" and advisory["derate"] == ACT_DERATE
    assert "run at 80% rate until then" in advisory["action"]


def test_high_criticality_raises_priority():
    assert run(press(band="watch", criticality="high")).advisory["priority"] == "P2"


def test_line_below_minimum_makes_it_p1():
    siblings = [press("press-01"), press("press-03", band="act")]
    advisory = run(press(band="watch"), siblings=siblings).advisory
    assert advisory["priority"] == "P1" and advisory["capacityAtRisk"] is True
    assert "line below minimum while it is down (1 of 2 presses)" in advisory["action"]


def test_a_silent_sibling_does_not_count_as_available():
    siblings = [press("press-01"), press("press-03", seen=T0 - timedelta(minutes=30))]
    assert run(press(band="watch"), siblings=siblings).advisory["priority"] == "P1"


def test_kit_reserved_by_another_press_must_be_ordered():
    advisory = run(press(band="watch"), reserved={"bearing-kit": 1}).advisory
    assert advisory["parts"] == "order"
    assert "order bearing-kit (lead time 3 d)" in advisory["action"]


def test_cooling_faults_need_the_coolant_pump_kit():
    advisory = run(press(band="watch", indicator="temperature")).advisory
    assert advisory["faultMode"] == "cooling" and advisory["kit"] == "coolant-pump" and advisory["parts"] == "order"
    assert advisory["action"].startswith("Service the cooling circuit")


def test_no_storeroom_means_no_parts():
    advisory = run(press(band="watch"), storeroom=None).advisory
    assert advisory["kit"] is None and advisory["parts"] == "none"


def test_advisory_id_is_stable_for_the_degradation_episode():
    since = iso(T0)
    assert advisory_id("press-02", since) == advisory_id("press-02", since)
    assert (
        run(press(band="watch"), now=T0).advisory["id"]
        == run(press(band="act"), now=T0 + timedelta(hours=1)).advisory["id"]
    )


def open_press(band="watch", priority="P3", **advisory_overrides):
    advisory = {**run(press(band="watch")).advisory, "workOrder": "WO-1", "priority": priority, **advisory_overrides}
    return press(band=band, advisory=advisory)


def test_an_open_advisory_escalates_when_the_press_reaches_act():
    later = T0 + timedelta(hours=1)
    siblings = [press("press-01", seen=later), press("press-03", seen=later)]
    decision = run(open_press(band="act"), siblings=siblings, now=later)
    assert decision.kind == "revise"
    revised = decision.advisory
    assert revised["priority"] == "P2" and revised["derate"] == ACT_DERATE and revised["revision"] == 2
    assert revised["dueBy"] == iso(T0 + timedelta(hours=25)) and revised["workOrder"] == "WO-1"
    assert decision.reason == "priority P3→P2, derate 20%"


def test_an_open_advisory_never_relaxes():
    subject = open_press(band="watch", priority="P1", derate=ACT_DERATE, capacityAtRisk=True)
    assert run(subject).kind == "none"


def test_an_ordered_kit_becomes_reserved_when_stock_arrives():
    subject = open_press(parts="order")
    decision = run(subject)
    assert decision.kind == "revise" and decision.advisory["parts"] == "reserved"
    assert "bearing-kit reserved" in decision.advisory["action"]


def test_capacity_risk_appearing_later_escalates_to_p1():
    decision = run(open_press(), siblings=[press("press-01"), press("press-03", band="act")])
    assert decision.advisory["priority"] == "P1" and decision.advisory["capacityAtRisk"] is True


@pytest.mark.parametrize(
    ("band", "maintained_at", "kind"),
    [
        ("healthy", T0 + timedelta(minutes=10), "resolve"),
        ("healthy", None, "none"),
        ("healthy", T0 - timedelta(days=1), "none"),
        ("watch", T0 + timedelta(minutes=10), "none"),
    ],
)
def test_resolution_needs_maintenance_after_the_advisory_and_healthy_telemetry(band, maintained_at, kind):
    subject = open_press(band=band)
    if maintained_at:
        subject.properties["lastMaintenance"] = {"at": iso(maintained_at), "workOrder": "WO-1"}
    assert run(subject, now=T0 + timedelta(minutes=20)).kind == kind


def test_line_status_counts_running_presses():
    presses = [press("press-01"), press("press-02", band="watch"), press("press-03", band="act")]
    assert line_status(presses, 2, T0) == {"availablePresses": 2, "capacityAtRisk": False}
    assert line_status(presses[2:], 2, T0) == {"availablePresses": 0, "capacityAtRisk": True}
    assert line_status(presses, None, T0)["capacityAtRisk"] is False
    assert not available(Twin("x", SITE, PRESS, {}), T0)
