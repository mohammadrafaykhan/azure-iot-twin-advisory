from datetime import timedelta

from twinloop.ingest import Ingestor, apply
from twinloop.models import PRESS
from twinloop.store import Twin

from .fakes import SITE, T0, new_store, reported, telemetry

ADVISORY = {
    "id": "adv-press-02-20261124T085500",
    "revision": 2,
    "priority": "P2",
    "faultMode": "bearing",
    "action": "Replace the main bearing on press-02 within 24 h.",
    "derate": 0.2,
    "dueBy": "2026-11-25T09:00:00.000Z",
    "parts": "reserved",
    "kit": "bearing-kit",
    "issuedAt": "2026-11-24T08:55:00.000Z",
    "workOrder": "WO-1",
    "deliveredRevision": 2,
}


def ack(revision=2, state="accepted", advisory_id=ADVISORY["id"], at="2026-11-24T09:00:04.000Z", **extra):
    return {"id": advisory_id, "revision": revision, "state": state, "derate": 0.2, "at": at, **extra}


def test_telemetry_updates_condition_and_ignores_older_readings():
    first = apply({}, [telemetry("press-02", T0 + timedelta(minutes=1), 2, vibration=5.0)])
    assert first["condition"]["sequence"] == 2
    same = apply(first, [telemetry("press-02", T0, 1, vibration=6.9)])
    assert same == first


def test_acknowledgement_is_recorded_on_the_matching_advisory():
    properties = apply({"advisory": ADVISORY}, [reported("press-02", T0, advisory=ack(reason="ok"))])
    assert properties["advisory"]["ack"] == {
        "revision": 2,
        "state": "accepted",
        "derate": 0.2,
        "reason": "ok",
        "at": "2026-11-24T09:00:04.000Z",
        "receivedAt": "2026-11-24T09:00:00.000Z",
    }


def test_acknowledgements_that_do_not_fit_are_ignored():
    base = {"advisory": ADVISORY}
    for value in (
        ack(advisory_id="adv-other"),
        ack(revision=3),
        ack(state="maybe"),
        ack(at="later"),
        None,
        "accepted",
    ):
        assert apply(base, [reported("press-02", T0, advisory=value)]) == base
    assert apply({}, [reported("press-02", T0, advisory=ack())]) == {}


def test_older_and_repeated_acknowledgements_do_not_overwrite():
    current = apply({"advisory": ADVISORY}, [reported("press-02", T0, advisory=ack())])
    repeated = apply(current, [reported("press-02", T0, advisory=ack(at="2026-11-24T09:30:00.000Z"))])
    assert repeated == current
    older = apply(current, [reported("press-02", T0, advisory=ack(revision=1, state="rejected"))])
    assert older == current
    changed = apply(current, [reported("press-02", T0, advisory=ack(state="rejected", reason="limit"))])
    assert changed["advisory"]["ack"]["state"] == "rejected"


def test_maintenance_reports_only_move_forward():
    later = {"at": "2026-11-24T10:00:00Z", "workOrder": "WO-1"}
    properties = apply({}, [reported("press-02", T0, lastMaintenance=later)])
    assert properties["lastMaintenance"] == {"at": "2026-11-24T10:00:00.000Z", "workOrder": "WO-1"}
    earlier = {"at": "2026-11-24T08:00:00Z", "workOrder": "WO-0"}
    assert apply(properties, [reported("press-02", T0, lastMaintenance=earlier)]) == properties
    assert apply({}, [reported("press-02", T0, lastMaintenance={"at": "soon"})]) == {}


def test_ingestor_writes_each_press_once_per_batch():
    store, container = new_store()
    for press_id in ("press-01", "press-02"):
        store.put(Twin(press_id, SITE, PRESS, {"name": press_id}))
    writes = container.writes
    events = [
        telemetry("press-01", T0, 1),
        telemetry("press-01", T0 + timedelta(minutes=1), 2),
        telemetry("press-02", T0, 1),
        telemetry("press-99", T0, 1),
    ]
    outcomes = Ingestor(store, SITE).ingest(events)
    assert outcomes == {"press-01": "updated", "press-02": "updated", "press-99": "no twin"}
    assert container.writes == writes + 2
    assert store.get(SITE, "press-01").get("condition")["sequence"] == 2
    assert Ingestor(store, SITE).ingest([telemetry("press-01", T0, 1)]) == {"press-01": "unchanged"}


def test_ingestor_finds_the_press_when_the_event_has_no_site():
    store, _ = new_store()
    store.put(Twin("press-01", SITE, PRESS, {}))
    event = telemetry("press-01", T0)
    unsited = type(event)(event.device_id, None, event.timestamp, event.sequence, event.readings, event.derate)
    assert Ingestor(store).ingest([unsited]) == {"press-01": "updated"}


def test_ingestor_ignores_twins_that_are_not_presses():
    store, _ = new_store()
    from twinloop.models import STOREROOM

    store.put(Twin("press-01", SITE, STOREROOM, {}))
    assert Ingestor(store, SITE).ingest([telemetry("press-01", T0)]) == {"press-01": "no twin"}
