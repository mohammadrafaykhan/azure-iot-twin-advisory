import json
from types import SimpleNamespace

import pytest

import function_app
from twinloop.hubevents import ReportedEvent, TelemetryEvent
from twinloop.settings import SettingsError, load_settings

from .fakes import T0, readings


def message(body, **properties):
    return SimpleNamespace(
        get_body=lambda: json.dumps(body).encode(),
        application_properties=properties,
        user_properties={},
        enqueued_time_utc=T0,
        message_id="m-1",
    )


def test_functions_are_indexed_with_their_triggers():
    functions = {f.get_function_name(): f for f in function_app.app.get_functions()}
    assert set(functions) == {"ingest", "advise"}
    ingest = functions["ingest"].get_bindings()[0]
    advise = functions["advise"].get_bindings()[0]
    assert ingest.type == "serviceBusTrigger" and ingest.connection == "ServiceBusConnection"
    assert advise.type == "cosmosDBTrigger" and advise.lease_container_name == "leases"
    assert advise.create_lease_container_if_not_exists is False


def test_messages_become_events_and_bad_ones_are_skipped():
    telemetry = {
        "schemaVersion": "1.0",
        "deviceId": "press-01",
        "sequence": 3,
        "timestamp": "2026-11-24T09:00:00Z",
        **readings(),
    }
    twin = {"properties": {"reported": {"lastMaintenance": {"at": "2026-11-24T09:00:00Z"}}}}
    events = function_app.to_events(
        [
            message(telemetry, **{"iothub-message-source": "Telemetry", "iothub-connection-device-id": "press-01"}),
            message(twin, **{"iothub-message-source": "twinChangeEvents", "deviceId": "press-01"}),
            message(
                {"schemaVersion": "9"}, **{"iothub-message-source": "Telemetry", "iothub-connection-device-id": "x"}
            ),
        ]
    )
    assert [type(e) for e in events] == [TelemetryEvent, ReportedEvent]


def test_settings_require_the_service_endpoints(monkeypatch):
    for name in ("COSMOS_ENDPOINT", "IOTHUB_HOSTNAME", "CMMS_URL", "SITE_ID", "AZURE_CLIENT_ID"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SettingsError, match="COSMOS_ENDPOINT"):
        load_settings()
    monkeypatch.setenv("COSMOS_ENDPOINT", "https://cosmos.example")
    monkeypatch.setenv("IOTHUB_HOSTNAME", "https://iot.example/")
    monkeypatch.setenv("CMMS_URL", "https://logic.example/invoke")
    settings = load_settings()
    assert settings.hub_hostname == "iot.example" and settings.site_id is None and settings.cosmos_container == "twins"
