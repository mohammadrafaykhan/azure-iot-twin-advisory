"""The closed loop end to end: telemetry → twins → advisory → work order → device → maintenance → resolved."""

from datetime import timedelta

import pytest

from service.graph import load_graph
from twinloop.ingest import Ingestor
from twinloop.reconcile import Reconciler, work_order_twin_id
from twinloop.timeutil import iso

from .fakes import SITE, Clock, FakeChannel, FakeCmms, new_store, plant_definition, reported, telemetry


class Loop:
    def __init__(self):
        self.store, self.container = new_store()
        load_graph(self.store, plant_definition())
        self.cmms, self.channel, self.clock = FakeCmms(), FakeChannel(), Clock()
        self.ingestor = Ingestor(self.store, SITE)
        self.reconciler = Reconciler(self.store, self.cmms, self.channel, self.clock)
        self.sequence = 0

    def readings(self, **by_press):
        """One minute of telemetry for every press; ``by_press`` overrides vibration (or vibration, temperature)."""
        now = self.clock.advance(60)
        self.sequence += 1
        events = []
        for press_id in ("press-01", "press-02", "press-03"):
            value = by_press.get(press_id.replace("-", "_"), 2.5)
            vibration, temperature = value if isinstance(value, tuple) else (value, 65.0)
            derate = (self.store.get(SITE, press_id).get("condition", {}) or {}).get("derate", 0.0)
            events.append(
                telemetry(press_id, now, self.sequence, derate=derate, vibration=vibration, temperature=temperature)
            )
        self.ingestor.ingest(events)

    def report(self, press_id, **properties):
        self.ingestor.ingest([reported(press_id, self.clock.now, **properties)])

    def device_accepts(self, press_id):
        advisory = self.channel.desired[press_id]
        self.report(
            press_id,
            advisory={
                "id": advisory["id"],
                "revision": advisory["revision"],
                "state": "accepted",
                "derate": advisory["derate"],
                "at": iso(self.clock.advance(2)),
            },
        )

    def reconcile(self):
        return self.reconciler.reconcile(SITE)

    def twin(self, twin_id):
        return self.store.get(SITE, twin_id)

    def advisory(self, press_id):
        return self.twin(press_id).get("advisory")


@pytest.fixture
def loop():
    instance = Loop()
    instance.readings()
    instance.reconcile()
    return instance


def test_healthy_line_needs_no_advisories(loop):
    assert loop.twin("line-a").get("status")["availablePresses"] == 3
    assert loop.cmms.calls == [] and loop.channel.sent == []


def test_the_whole_loop(loop):
    # press-02's bearing starts to fail: watch band after two readings → P3 advisory, kit reserved.
    loop.readings(press_02=5.0)
    assert loop.reconcile() == []
    loop.readings(press_02=5.0)
    actions = loop.reconcile()
    assert actions[0].startswith("issue press-02") and actions[-1] == "deliver press-02: revision 1"
    advisory = loop.advisory("press-02")
    assert (
        advisory["priority"] == "P3" and advisory["parts"] == "reserved" and advisory["workOrder"] == "WO-261124-0001"
    )
    assert advisory["deliveredRevision"] == 1
    assert loop.channel.desired["press-02"]["action"] == advisory["action"]
    work_order = loop.twin(work_order_twin_id("WO-261124-0001"))
    assert work_order.get("status") == "open" and work_order.get("pressId") == "press-02"
    assert work_order.id in [r.target for r in loop.store.graph(SITE).relationships if r.name == "hasWorkOrder"]

    # Converged: running again changes nothing.
    writes = loop.container.writes
    assert loop.reconcile() == [] and loop.container.writes == writes

    # The press accepts; the twin records it.
    loop.device_accepts("press-02")
    assert loop.advisory("press-02")["ack"]["state"] == "accepted"

    # It gets worse: act band → P2 with a derate, same work order, revision 2.
    loop.readings(press_02=6.8)
    loop.readings(press_02=6.8)
    actions = loop.reconcile()
    assert "revise press-02: priority P3→P2, derate 20%" in actions
    assert loop.cmms.orders[advisory["id"]]["priority"] == "P2"
    assert loop.channel.desired["press-02"]["revision"] == 2 and loop.channel.desired["press-02"]["derate"] == 0.2
    assert loop.twin("line-a").get("status") == {**loop.twin("line-a").get("status"), "availablePresses": 2}
    loop.device_accepts("press-02")

    # press-03 starts to fail too: the line would drop below its minimum → P1, and the only kit is taken.
    loop.readings(press_02=6.8, press_03=5.0)
    loop.readings(press_02=6.8, press_03=5.0)
    loop.reconcile()
    second = loop.advisory("press-03")
    assert second["priority"] == "P1" and second["capacityAtRisk"] is True and second["parts"] == "order"
    assert "order bearing-kit (lead time 3 d)" in second["action"]

    # The storeroom receives a kit: press-03's advisory is revised to reserved.
    loop.store.update(SITE, "storeroom", lambda t: {**t.properties, "stock": {**t.get("stock"), "bearing-kit": 2}})
    actions = loop.reconcile()
    assert "revise press-03: bearing-kit now reserved" in actions
    assert loop.advisory("press-03")["parts"] == "reserved" and loop.advisory("press-03")["revision"] == 2

    # The technician replaces press-02's bearing; healthy telemetry follows → resolved.
    loop.report("press-02", lastMaintenance={"at": iso(loop.clock.advance(5)), "workOrder": "WO-261124-0001"})
    loop.readings(press_03=5.0)
    assert not any(a.startswith("resolve") for a in loop.reconcile())
    loop.readings(press_03=5.0)
    actions = loop.reconcile()
    assert "resolve press-02: maintained and healthy again" in actions
    assert loop.cmms.orders[advisory["id"]]["status"] == "closed"
    assert loop.twin(work_order_twin_id("WO-261124-0001")).get("status") == "closed"
    assert loop.twin("storeroom").get("stock")["bearing-kit"] == 1
    assert loop.twin("storeroom").get("consumedBy") == ["WO-261124-0001"]
    assert loop.channel.desired["press-02"] is None
    assert loop.advisory("press-02") is None
    history = loop.twin("press-02").get("lastAdvisory")
    assert history["id"] == advisory["id"] and history["workOrder"] == "WO-261124-0001"
    assert history["acknowledgedAt"] and history["maintainedAt"] and history["resolvedAt"]
    assert history["revision"] == 2 and history["revisedAt"] > history["issuedAt"]

    # press-03 keeps its P1 (advisories never relax) and the loop is quiet again.
    assert loop.advisory("press-03")["priority"] == "P1"
    writes = loop.container.writes
    assert loop.reconcile() == [] and loop.container.writes == writes


def test_a_failed_work_order_call_is_retried_without_duplicates(loop):
    loop.cmms.fail = "open"
    loop.readings(press_02=5.0)
    loop.readings(press_02=5.0)
    assert loop.reconcile() == [] and loop.advisory("press-02") is None
    loop.cmms.fail = None
    loop.readings(press_02=5.0)
    loop.reconcile()
    assert loop.advisory("press-02")["workOrder"] == "WO-261124-0001"
    assert len(loop.cmms.orders) == 1


def test_a_failed_delivery_is_retried_on_the_next_change(loop):
    loop.channel.fail = True
    loop.readings(press_02=5.0)
    loop.readings(press_02=5.0)
    loop.reconcile()
    assert loop.advisory("press-02")["deliveredRevision"] == 0
    loop.channel.fail = False
    assert loop.reconcile() == ["deliver press-02: revision 1"]
    assert loop.advisory("press-02")["deliveredRevision"] == 1


def test_a_resolve_retried_after_a_failure_consumes_the_kit_once(loop):
    loop.readings(press_02=5.0)
    loop.readings(press_02=5.0)
    loop.reconcile()
    loop.report("press-02", lastMaintenance={"at": iso(loop.clock.advance(5))})
    loop.readings()
    loop.readings()
    loop.channel.fail = True
    loop.reconcile()
    assert loop.advisory("press-02") is not None
    loop.channel.fail = False
    assert "resolve press-02: maintained and healthy again" in loop.reconcile()
    assert loop.twin("storeroom").get("stock")["bearing-kit"] == 0
    assert loop.cmms.calls.count(("close", loop.twin("press-02").get("lastAdvisory")["id"])) == 2


def test_a_press_that_goes_silent_reduces_line_availability(loop):
    loop.clock.advance(timedelta(minutes=20).total_seconds())
    actions = loop.reconcile()
    assert "line line-a: 0 available, at risk True" in actions
