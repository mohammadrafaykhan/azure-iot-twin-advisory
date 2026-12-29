import asyncio
import json
import random
from types import SimpleNamespace

import pytest
from azure.iot.device import exceptions

from device.__main__ import parse_degrade
from device.config import ConfigError
from device.machine import BASE_WEAR_RATE, MachineSimulator, MachineState
from device.press import MAINTENANCE_METHOD, Backoff, LocalPolicy, Press
from twinloop.condition import health

ADVISORY = {
    "id": "adv-press-02-20261124T090300",
    "revision": 1,
    "priority": "P2",
    "faultMode": "bearing",
    "action": "Replace the main bearing on press-02 within 24 h; run at 80% rate until then.",
    "derate": 0.2,
    "dueBy": "2026-11-25T09:05:00.000Z",
    "workOrder": "WO-261124-0001",
}


class FakeHub:
    def __init__(self, *, twin=None, send_error=None, on_send=None):
        self.twin = twin or {"desired": {"$version": 1}, "reported": {}}
        self.send_error, self.on_send = send_error, on_send
        self.sent, self.reported, self.responses = [], [], []
        self.on_twin_desired_properties_patch_received = None
        self.on_method_request_received = None

    async def connect(self):
        pass

    async def shutdown(self):
        pass

    async def get_twin(self):
        return self.twin

    async def patch_twin_reported_properties(self, patch):
        self.reported.append(patch)

    async def send_message(self, message):
        if self.send_error:
            raise self.send_error
        self.sent.append(json.loads(message.data))
        if self.on_send:
            await self.on_send(self)

    async def send_method_response(self, response):
        self.responses.append(response)


def make_press(hubs, state=None, policy=None):
    machine = MachineSimulator(state or MachineState(), random.Random(1))
    queue = list(hubs)
    press = Press(
        "press-02",
        client_factory=lambda: queue.pop(0),
        machine=machine,
        policy=policy,
        backoff=Backoff(base_s=0.001, cap_s=0.001),
        rng=random.Random(2),
    )
    return press, machine


async def run_once(press, hub):
    stop = asyncio.Event()

    async def stop_after_send(_):
        stop.set()

    hub.on_send = stop_after_send
    await asyncio.wait_for(press.run(stop), timeout=5)


# --- machine ------------------------------------------------------------------------------


def test_a_bearing_fault_raises_vibration_and_a_cooling_fault_raises_temperature():
    bearing = MachineSimulator(MachineState(wear=0.6, fault="bearing"), random.Random(3)).read()
    cooling = MachineSimulator(MachineState(wear=0.6, fault="cooling"), random.Random(3)).read()
    assert health(bearing)[1] == "vibration" and health(cooling)[1] == "temperature"
    assert bearing["vibration_mm_s"] > 5.5 and cooling["temperature_c"] > 85


def test_degraded_press_reaches_watch_then_act_at_the_documented_pace():
    machine = MachineSimulator(MachineState(fault="bearing", wear_rate=40.0), random.Random(5))
    indexes = []
    for _ in range(40):
        machine.step()
        indexes.append(health(machine.read())[0])
    first_watch = next(i for i, v in enumerate(indexes, 1) if v < 60)
    first_act = next(i for i, v in enumerate(indexes, 1) if v < 25)
    assert 5 <= first_watch <= 14 and 10 <= first_act <= 24


def test_derate_slows_wear_and_production():
    full = MachineSimulator(MachineState(wear_rate=40.0), random.Random(7))
    derated = MachineSimulator(MachineState(wear_rate=40.0, derate=0.2), random.Random(7))
    for _ in range(10):
        full.step()
        derated.step()
    assert derated.state.wear == pytest.approx(full.state.wear * 0.5)
    assert derated.read()["strokes_per_min"] < 25


def test_maintenance_resets_wear_and_the_wear_rate():
    machine = MachineSimulator(MachineState(wear=0.8, wear_rate=40.0))
    machine.maintain()
    assert machine.state.wear == 0.0 and machine.state.wear_rate == BASE_WEAR_RATE
    with pytest.raises(ValueError):
        machine.set_derate(1.0)
    with pytest.raises(ValueError):
        MachineSimulator(MachineState(fault="hydraulics"))


def test_degrade_option_parsing():
    assert parse_degrade(["press-02", "press-03:cooling"]) == {"press-02": "bearing", "press-03": "cooling"}
    with pytest.raises(ConfigError):
        parse_degrade(["press-02:hydraulics"])


# --- press --------------------------------------------------------------------------------


async def test_telemetry_carries_derate_and_production_rate():
    hub = FakeHub()
    press, _ = make_press([hub])
    await run_once(press, hub)
    message = hub.sent[0]
    assert message["schemaVersion"] == "1.0" and message["derate"] == 0.0 and message["strokes_per_min"] > 29
    assert hub.reported[0]["advisory"] is None and hub.reported[0]["firmwareVersion"]


async def test_an_advisory_waiting_in_the_twin_is_applied_on_connect():
    hub = FakeHub(twin={"desired": {"$version": 4, "advisory": ADVISORY}, "reported": {}})
    press, machine = make_press([hub])
    await run_once(press, hub)
    report = hub.reported[0]["advisory"]
    assert report["state"] == "accepted" and report["derate"] == 0.2 and report["revision"] == 1
    assert machine.state.derate == 0.2 and hub.sent[0]["derate"] == 0.2


async def test_advisory_beyond_the_local_limit_is_rejected():
    press, machine = make_press([], policy=LocalPolicy(max_derate=0.1))
    hub = FakeHub()
    press._client = hub
    await press.on_desired_patch({"$version": 5, "advisory": ADVISORY})
    report = hub.reported[0]["advisory"]
    assert report["state"] == "rejected" and "exceeds the local limit of 10%" in report["reason"]
    assert machine.state.derate == 0.0


@pytest.mark.parametrize("derate", [-0.1, 1.0, "fast", None])
async def test_malformed_derates_are_rejected(derate):
    press, _ = make_press([])
    hub = FakeHub()
    press._client = hub
    await press.on_desired_patch({"advisory": {**ADVISORY, "derate": derate}})
    assert hub.reported[0]["advisory"]["state"] == "rejected"


async def test_advisory_without_id_or_revision_is_ignored():
    press, _ = make_press([])
    hub = FakeHub()
    press._client = hub
    await press.on_desired_patch({"advisory": {"derate": 0.1}})
    await press.on_desired_patch({"advisory": {**ADVISORY, "revision": "2"}})
    assert hub.reported == [{"advisory": None}, {"advisory": None}]


async def test_clearing_the_advisory_restores_full_rate():
    press, machine = make_press([])
    hub = FakeHub()
    press._client = hub
    await press.on_desired_patch({"advisory": ADVISORY})
    await press.on_desired_patch({"advisory": None, "$version": 9})
    assert machine.state.derate == 0.0 and hub.reported[-1] == {"advisory": None}
    assert press.advisory is None


async def test_maintenance_method_resets_wear_and_reports_the_work_order():
    press, machine = make_press([], state=MachineState(wear=0.7, wear_rate=40.0))
    hub = FakeHub()
    press._client = hub
    request = SimpleNamespace(name=MAINTENANCE_METHOD, payload={"workOrder": "WO-261124-0001"}, request_id="1")
    await press.on_method_request(request)
    assert machine.state.wear == 0.0
    maintenance = hub.reported[0]["lastMaintenance"]
    assert maintenance["workOrder"] == "WO-261124-0001" and maintenance["at"].endswith("Z")
    assert hub.responses[0].status == 200


async def test_unknown_methods_get_404():
    press, _ = make_press([])
    hub = FakeHub()
    press._client = hub
    await press.on_method_request(SimpleNamespace(name="Explode", payload=None, request_id="2"))
    assert hub.responses[0].status == 404 and hub.reported == []


async def test_press_reconnects_after_a_dropped_connection():
    first = FakeHub(send_error=exceptions.ConnectionDroppedError("gone"))
    second = FakeHub()
    press, _ = make_press([first, second])
    await run_once(press, second)
    assert second.sent and not first.sent
