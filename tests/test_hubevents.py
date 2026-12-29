import json

import pytest

from twinloop.hubevents import InvalidEvent, ReportedEvent, TelemetryEvent, parse

from .fakes import T0, readings


def telemetry_body(**overrides):
    body = {
        "schemaVersion": "1.0",
        "deviceId": "press-02",
        "sequence": 7,
        "timestamp": "2026-11-24T09:00:00.123Z",
        "derate": 0.2,
        **readings(),
    }
    body.update(overrides)
    return json.dumps(body).encode()


TELEMETRY_PROPS = {
    "iothub-message-source": "Telemetry",
    "iothub-connection-device-id": "press-02",
    "siteId": "plant-01",
}


def test_parses_telemetry_with_site_enrichment():
    event = parse(telemetry_body(), TELEMETRY_PROPS, T0)
    assert isinstance(event, TelemetryEvent)
    assert (event.device_id, event.site_id, event.sequence, event.derate) == ("press-02", "plant-01", 7, 0.2)
    assert event.readings["vibration_mm_s"] == 2.5 and event.timestamp.microsecond == 123000


def test_properties_without_the_iothub_prefix_are_accepted():
    props = {"message-source": "Telemetry", "connection-device-id": "press-02"}
    assert parse(telemetry_body(), props, T0).site_id is None


def test_missing_twin_tag_enrichment_means_no_site():
    props = {**TELEMETRY_PROPS, "siteId": "$twin.tags.siteId"}
    assert parse(telemetry_body(), props, T0).site_id is None


@pytest.mark.parametrize(
    ("body", "props", "message"),
    [
        (telemetry_body(deviceId="press-01"), TELEMETRY_PROPS, "not the sender"),
        (telemetry_body(schemaVersion="2.0"), TELEMETRY_PROPS, "schemaVersion"),
        (telemetry_body(sequence=-1), TELEMETRY_PROPS, "sequence"),
        (telemetry_body(timestamp="noon"), TELEMETRY_PROPS, "timestamp"),
        (telemetry_body(vibration_mm_s="high"), TELEMETRY_PROPS, "vibration_mm_s"),
        (telemetry_body(temperature_c=float("nan")), TELEMETRY_PROPS, "temperature_c"),
        (telemetry_body(derate=1.5), TELEMETRY_PROPS, "derate"),
        (b"not json", TELEMETRY_PROPS, "not JSON"),
        (b"[1, 2]", TELEMETRY_PROPS, "object"),
        (telemetry_body(), {"iothub-message-source": "Telemetry"}, "device-id"),
        (telemetry_body(), {"deviceId": "press-02"}, "unexpected message source None"),
        (telemetry_body(), {**TELEMETRY_PROPS, "iothub-message-source": "deviceLifecycleEvents"}, "unexpected"),
    ],
)
def test_invalid_messages_are_rejected(body, props, message):
    with pytest.raises(InvalidEvent, match=message):
        parse(body, props, T0)


def test_parses_reported_property_changes():
    body = {"version": 9, "properties": {"reported": {"advisory": {"id": "a"}, "$version": 5, "$metadata": {}}}}
    props = {"iothub-message-source": "twinChangeEvents", "deviceId": "press-02", "siteId": "plant-01"}
    event = parse(json.dumps(body), props, T0)
    assert isinstance(event, ReportedEvent)
    assert event.version == 5 and event.reported == {"advisory": {"id": "a"}} and event.at == T0


def test_twin_change_without_reported_properties_is_rejected():
    props = {"iothub-message-source": "twinChangeEvents", "iothub-connection-device-id": "press-02"}
    with pytest.raises(InvalidEvent, match="reported"):
        parse(json.dumps({"properties": {"desired": {}}}), props, T0)


# Live shape on a Service Bus endpoint: no iothub-message-source.
SERVICE_BUS_TELEMETRY = {
    "iothub-connection-auth-generation-id": "638999",
    "iothub-connection-auth-method": '{"scope":"device","type":"x509Certificate","issuer":"external"}',
    "iothub-connection-device-id": "press-02",
    "iothub-enqueuedtime": "2026-11-24T16:23:41.3Z",
    "schemaVersion": "1.0",
    "siteId": "plant-01",
}


def test_service_bus_telemetry_without_a_message_source():
    event = parse(telemetry_body(), SERVICE_BUS_TELEMETRY, T0)
    assert isinstance(event, TelemetryEvent) and event.site_id == "plant-01"


@pytest.mark.parametrize(
    "props",
    [
        {"iothub-message-schema": "twinChangeNotification", "deviceId": "press-02", "opType": "updateTwin"},
        {"opType": "updateTwin", "deviceId": "press-02"},
        {"iothub-connection-device-id": "press-02"},
    ],
)
def test_service_bus_twin_changes_are_recognised(props):
    body = {"version": 3, "properties": {"reported": {"lastMaintenance": {"at": "2026-11-24T09:00:00Z"}}}}
    event = parse(json.dumps(body), {**props, "siteId": "plant-01"}, T0)
    assert isinstance(event, ReportedEvent) and event.device_id == "press-02"
