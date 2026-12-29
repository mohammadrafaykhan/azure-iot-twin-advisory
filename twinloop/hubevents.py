"""IoT Hub messages as the Service Bus queue delivers them.

Two routes feed the queue: device telemetry and reported-property changes. IoT Hub
copies its system properties and the ``siteId`` enrichment into the message's
application properties. On a Service Bus endpoint it does not set
``iothub-message-source`` (seen live), so the source is recognised from the twin
change markers (``iothub-message-schema: twinChangeNotification``, ``opType``) or,
failing those, from the body's shape. The device ID always comes from the
authenticated connection or the hub's notification, never from a telemetry body.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from twinloop.condition import READINGS
from twinloop.timeutil import parse_time

TELEMETRY = "Telemetry"
TWIN_CHANGE = "twinChangeEvents"
SCHEMA_VERSION = "1.0"


class InvalidEvent(ValueError):
    """A message that cannot be applied; it is logged and skipped rather than retried."""


@dataclass(frozen=True)
class TelemetryEvent:
    device_id: str
    site_id: str | None
    timestamp: datetime
    sequence: int
    readings: dict[str, float]
    derate: float


@dataclass(frozen=True)
class ReportedEvent:
    device_id: str
    site_id: str | None
    at: datetime
    version: int | None
    reported: dict[str, Any] = field(default_factory=dict)


Event = TelemetryEvent | ReportedEvent


def _text(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


def _lookup(properties: Mapping[str, Any], name: str) -> str | None:
    for key in (f"iothub-{name}", name):
        if properties.get(key) not in (None, ""):
            return _text(properties[key])
    return None


def _site(properties: Mapping[str, Any]) -> str | None:
    value = _lookup(properties, "siteId")
    # An enrichment whose twin path is missing arrives as the literal path.
    return None if value is None or value.startswith("$") else value


def _number(body: dict[str, Any], name: str) -> float:
    value = body.get(name)
    if not isinstance(value, int | float) or isinstance(value, bool) or not math.isfinite(value):
        raise InvalidEvent(f"{name} must be a finite number")
    return float(value)


def _source(properties: Mapping[str, Any], payload: dict[str, Any]) -> str | None:
    explicit = _lookup(properties, "message-source")
    if explicit:
        return explicit
    if _lookup(properties, "message-schema") == "twinChangeNotification" or properties.get("opType"):
        return TWIN_CHANGE
    if "schemaVersion" not in payload and isinstance((payload.get("properties") or {}).get("reported"), dict):
        return TWIN_CHANGE
    if _lookup(properties, "connection-device-id"):
        return TELEMETRY
    return None


def parse(body: bytes | str, properties: Mapping[str, Any], enqueued_at: datetime) -> Event:
    device_id = _lookup(properties, "connection-device-id") or _lookup(properties, "deviceId")
    if not device_id:
        raise InvalidEvent("missing iothub-connection-device-id (or deviceId)")
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise InvalidEvent(f"body is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise InvalidEvent("body is not a JSON object")
    site_id = _site(properties)
    source = _source(properties, payload)

    if source == TELEMETRY:
        if payload.get("schemaVersion") != SCHEMA_VERSION:
            raise InvalidEvent(f"unsupported schemaVersion {payload.get('schemaVersion')!r}")
        if payload.get("deviceId") not in (None, device_id):
            raise InvalidEvent(f"body deviceId {payload.get('deviceId')!r} is not the sender {device_id!r}")
        sequence = payload.get("sequence")
        if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 0:
            raise InvalidEvent("sequence must be a non-negative integer")
        try:
            timestamp = parse_time(str(payload["timestamp"]))
        except (KeyError, ValueError) as exc:
            raise InvalidEvent("timestamp must be ISO 8601") from exc
        readings = {name: _number(payload, name) for name in READINGS}
        derate = _number(payload, "derate") if "derate" in payload else 0.0
        if not 0.0 <= derate < 1.0:
            raise InvalidEvent("derate must be in [0, 1)")
        return TelemetryEvent(device_id, site_id, timestamp, sequence, readings, derate)

    if source == TWIN_CHANGE:
        reported = (payload.get("properties") or {}).get("reported")
        if not isinstance(reported, dict):
            raise InvalidEvent("twin change without reported properties")
        version = reported.get("$version")
        return ReportedEvent(
            device_id,
            site_id,
            enqueued_at,
            version if isinstance(version, int) and not isinstance(version, bool) else None,
            {k: v for k, v in reported.items() if not k.startswith("$")},
        )

    raise InvalidEvent(f"unexpected message source {source!r}")
