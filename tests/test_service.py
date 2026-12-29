import copy
import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from service.certs import ensure_identity, thumbprint
from service.cli import Services, main
from service.config import ConfigError, ServiceConfig
from service.graph import advisories, load_graph, render
from service.workorders import to_row
from twinloop.cmms import LogicAppCmms, request_body
from twinloop.hub import DEVICE_FIELDS, HubRegistry, device_advisory
from twinloop.rest import ApiError, Response

from .fakes import SITE, new_store, plant_definition
from .test_ingest import ADVISORY

CONFIG = ServiceConfig("iot-twins.azure-devices.net", "https://cosmos.example", "sttwins", SITE, Path("certs"))


class FakeRequester:
    """Replays scripted responses keyed by (method, path) and records every call."""

    def __init__(self, routes=None):
        self.routes = {key: list(value) for key, value in (routes or {}).items()}
        self.calls = []

    def request(self, method, path, *, body=None, headers=None):
        self.calls.append((method, path, body, headers or {}))
        queue = self.routes.get((method, path))
        if not queue:
            return Response(200, {})
        outcome = queue.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeWorkOrders:
    def __init__(self):
        self.queries = []

    def list(self, site_id, status):
        self.queries.append((site_id, status))
        return [{"workOrder": "WO-1", "status": status or "open"}]


def loaded_store():
    store, container = new_store()
    load_graph(store, plant_definition())
    return store, container


def run_cli(argv, store=None, hub_routes=None, tmp_path=None):
    store = store or loaded_store()[0]
    requester = FakeRequester(hub_routes)
    services = Services(hub=HubRegistry(requester), store=store, workorders=FakeWorkOrders())
    config = CONFIG if tmp_path is None else ServiceConfig(**{**CONFIG.__dict__, "certs_dir": tmp_path})

    @contextmanager
    def factory(_):
        yield services

    return main(argv, config_loader=lambda: config, services_factory=factory), requester, services


# --- graph loading ------------------------------------------------------------------------


def test_load_creates_then_reports_unchanged():
    store, _ = new_store()
    first = load_graph(store, plant_definition())
    assert set(first["created"]) == {"plant-01", "line-a", "press-01", "press-02", "press-03", "storeroom"}
    assert first["relationships"] == 5
    again = load_graph(store, plant_definition())
    assert again["created"] == [] and again["updated"] == [] and len(again["unchanged"]) == 6


def test_reload_updates_static_properties_and_keeps_runtime_state():
    store, _ = loaded_store()
    store.update(SITE, "press-02", lambda t: {**t.properties, "advisory": ADVISORY})
    definition = plant_definition()
    definition["twins"][3]["properties"]["criticality"] = "high"
    result = load_graph(store, definition)
    assert result["updated"] == ["press-02"]
    press = store.get(SITE, "press-02")
    assert press.get("criticality") == "high" and press.get("advisory")["id"] == ADVISORY["id"]


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d["twins"][2]["properties"].update(criticality="extreme"), "not in"),
        (
            lambda d: d["relationships"].append({"source": "line-a", "name": "contains", "target": "storeroom"}),
            "must target",
        ),
        (
            lambda d: d["relationships"].append({"source": "line-a", "name": "contains", "target": "press-9"}),
            "must be twins",
        ),
        (lambda d: d["twins"].append(copy.deepcopy(d["twins"][0])), "defined twice"),
        (lambda d: d.pop("siteId"), "siteId"),
    ],
)
def test_invalid_definitions_write_nothing(mutate, message):
    store, container = new_store()
    definition = plant_definition()
    mutate(definition)
    with pytest.raises(ValueError, match=message):
        load_graph(store, definition)
    assert container.writes == 0


def test_render_shows_the_tree_with_advisories_and_stock():
    store, _ = loaded_store()
    store.update(SITE, "press-02", lambda t: {**t.properties, "advisory": {**ADVISORY, "ack": None}})
    store.update(SITE, "line-a", lambda t: {**t.properties, "status": {"availablePresses": 1, "capacityAtRisk": True}})
    text = render(store.graph(SITE))
    lines = text.splitlines()
    assert lines[0] == "plant-01  Plant 01"
    assert "line-a  Line A  minimum 2  available 1  CAPACITY AT RISK" in lines[1]
    assert "press-01   no telemetry yet" in text
    assert "| P2 WO-1 r2 pending" in text
    assert lines[-1] == "└─ storeroom  bearing-kit 1 (1 reserved), coolant-pump 1"


def test_advisories_report_the_loop_timings():
    store, _ = loaded_store()
    open_advisory = {**ADVISORY, "ack": {"revision": 2, "state": "accepted", "at": "2026-11-24T08:55:06.500Z"}}
    store.update(SITE, "press-02", lambda t: {**t.properties, "advisory": open_advisory})
    history = {
        "id": "adv-press-03-1",
        "priority": "P1",
        "workOrder": "WO-2",
        "issuedAt": "2026-11-24T08:00:00.000Z",
        "acknowledgedAt": "2026-11-24T08:00:04.000Z",
        "maintainedAt": "2026-11-24T08:30:00.000Z",
        "resolvedAt": "2026-11-24T08:32:30.000Z",
    }
    store.update(SITE, "press-03", lambda t: {**t.properties, "lastAdvisory": history})
    rows = {row["press"]: row for row in advisories(store.graph(SITE))}
    assert rows["press-02"]["secondsToAck"] == 6.5 and rows["press-02"]["delivered"] is True
    assert rows["press-03"]["secondsToAck"] == 4.0
    assert rows["press-03"]["secondsMaintenanceToResolved"] == 150.0 and rows["press-03"]["minutesOpen"] == 32.5


# --- CLI ----------------------------------------------------------------------------------


def test_graph_command_prints_the_tree(capsys):
    code, _, _ = run_cli(["graph"])
    assert code == 0 and capsys.readouterr().out.startswith("plant-01  Plant 01")


def test_stock_command_updates_the_storeroom(capsys):
    store, _ = loaded_store()
    code, _, _ = run_cli(["stock", "bearing-kit", "3"], store=store)
    assert code == 0 and json.loads(capsys.readouterr().out)["stock"]["bearing-kit"] == 3
    assert store.get(SITE, "storeroom").get("stock") == {"bearing-kit": 3, "coolant-pump": 1}


def test_maintain_sends_the_open_work_order_number(capsys):
    store, _ = loaded_store()
    store.update(SITE, "press-02", lambda t: {**t.properties, "advisory": ADVISORY})
    routes = {("POST", "/twins/press-02/methods"): [Response(200, {"status": 200, "payload": {"completedAt": "x"}})]}
    code, requester, _ = run_cli(["maintain", "press-02"], store=store, hub_routes=routes)
    assert code == 0
    assert requester.calls[0][2]["methodName"] == "CompleteMaintenance"
    assert requester.calls[0][2]["payload"] == {"workOrder": "WO-1"}
    assert json.loads(capsys.readouterr().out)["workOrder"] == "WO-1"


def test_maintain_rejects_twins_that_are_not_presses(capsys):
    code, _, _ = run_cli(["maintain", "storeroom"])
    assert code == 2 and "not a press twin" in capsys.readouterr().err


def test_interval_all_targets_every_press_twin():
    code, requester, _ = run_cli(["interval", "--all", "--ms", "20000"])
    assert code == 0
    assert [c[1] for c in requester.calls] == ["/twins/press-01", "/twins/press-02", "/twins/press-03"]
    assert run_cli(["interval", "press-01", "--all", "--ms", "20000"])[0] == 2


def test_twins_show_and_workorders(capsys):
    code, _, _ = run_cli(["twins", "show", "line-a"])
    shown = json.loads(capsys.readouterr().out)
    assert (
        code == 0
        and len(shown["relationships"]) == 3
        and shown["incoming"] == [{"source": "plant-01", "name": "hasLine"}]
    )
    code, _, services = run_cli(["workorders", "--status", "open"])
    assert code == 0 and services.workorders.queries == [(SITE, "open")]
    assert run_cli(["twins", "show", "nothing"])[0] == 2


def test_twins_load_reads_the_file(tmp_path, capsys):
    path = tmp_path / "plant.json"
    path.write_text(json.dumps(plant_definition()), encoding="utf-8")
    store, _ = new_store()
    code, _, _ = run_cli(["twins", "load", str(path)], store=store)
    assert code == 0 and len(json.loads(capsys.readouterr().out)["created"]) == 6
    assert run_cli(["twins", "load", str(tmp_path / "missing.json")], store=store)[0] == 2


def test_devices_add_creates_certificates_and_tags_the_site(tmp_path, capsys):
    routes = {("GET", "/devices/press-01"): [ApiError(404, "not found")]}
    code, requester, _ = run_cli(["devices", "add", "press-01"], hub_routes=routes, tmp_path=tmp_path)
    assert code == 0
    put = next(c for c in requester.calls if c[0] == "PUT")
    cert, _ = ensure_identity(tmp_path, "press-01")
    assert put[2]["authentication"]["x509Thumbprint"]["primaryThumbprint"] == thumbprint(cert)
    tags = next(c for c in requester.calls if c[0] == "PATCH")
    assert tags[2] == {"tags": {"siteId": SITE}}


def test_configuration_and_api_errors_map_to_exit_codes(capsys):
    def broken():
        raise ConfigError("COSMOS_ENDPOINT is not set")

    assert main(["graph"], config_loader=broken) == 2
    routes = {("POST", "/twins/press-02/methods"): [ApiError(404, "device offline")]}
    assert run_cli(["maintain", "press-02"], hub_routes=routes)[0] == 1


# --- adapters -----------------------------------------------------------------------------


def test_send_advisory_patches_only_the_device_fields():
    requester = FakeRequester(
        {("PATCH", "/twins/press-02"): [Response(200, {"properties": {"desired": {"$version": 7}}})]}
    )
    version = HubRegistry(requester).send_advisory("press-02", {**ADVISORY, "ack": {"state": "accepted"}})
    _method, _path, body, headers = requester.calls[0]
    assert version == 7 and headers == {"If-Match": "*"}
    assert set(body["properties"]["desired"]["advisory"]) == set(DEVICE_FIELDS)
    HubRegistry(requester).send_advisory("press-02", None)
    assert requester.calls[1][2] == {"properties": {"desired": {"advisory": None}}}
    assert "deliveredRevision" not in device_advisory(ADVISORY)


def test_cmms_request_body_and_url_rules():
    body = request_body("open", SITE, "press-02", ADVISORY)
    assert body["advisoryId"] == ADVISORY["id"] and body["summary"] == ADVISORY["action"] and body["revision"] == 2
    with pytest.raises(ValueError, match="shared access signature"):
        LogicAppCmms("https://prod.logic.azure.com/workflows/x/triggers/manual/paths/invoke?sig=abc", object())
    with pytest.raises(ValueError, match="https"):
        LogicAppCmms("http://prod.logic.azure.com/workflows/x", object())


def test_work_order_rows_use_camel_case():
    row = to_row({"PartitionKey": SITE, "RowKey": "adv-1", "WorkOrder": "WO-1", "Status": "open", "Revision": 2})
    assert row == {"advisoryId": "adv-1", "workOrder": "WO-1", "status": "open", "revision": 2}
