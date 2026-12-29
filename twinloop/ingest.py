"""Apply IoT Hub events to press twins.

Telemetry updates the condition; reported properties carry acknowledgements and maintenance.

Events for one press in a batch become one twin write. Telemetry older than the
twin's last reading is ignored, so a redelivered or reordered message cannot
move the condition backwards.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Sequence
from copy import deepcopy
from datetime import datetime
from typing import Any

from twinloop import condition
from twinloop.hubevents import Event, ReportedEvent, TelemetryEvent
from twinloop.models import PRESS
from twinloop.store import Twin, TwinStore
from twinloop.timeutil import iso, parse_time

logger = logging.getLogger("twinloop.ingest")
ACK_STATES = ("accepted", "rejected")


def apply_telemetry(properties: dict[str, Any], event: TelemetryEvent) -> None:
    previous = properties.get("condition") or {}
    last = previous.get("lastTelemetry")
    if last and parse_time(last) >= event.timestamp:
        return
    properties["condition"] = condition.update(previous, event.readings, event.timestamp, event.sequence, event.derate)


def _ack(value: Any, advisory: dict[str, Any] | None, received: datetime) -> dict[str, Any] | None:
    if not isinstance(value, dict) or not advisory or value.get("id") != advisory.get("id"):
        return None
    revision, state = value.get("revision"), value.get("state")
    if not isinstance(revision, int) or isinstance(revision, bool) or state not in ACK_STATES:
        return None
    current = advisory.get("ack") or {}
    if revision > advisory.get("revision", 0) or revision < current.get("revision", 0):
        return None
    if current.get("revision") == revision and current.get("state") == state:
        return None  # the same decision reported again (for example after a reconnect)
    ack: dict[str, Any] = {"revision": revision, "state": state}
    derate = value.get("derate")
    if isinstance(derate, int | float) and not isinstance(derate, bool):
        ack["derate"] = float(derate)
    if isinstance(value.get("reason"), str):
        ack["reason"] = value["reason"][:200]
    try:
        ack["at"] = iso(parse_time(str(value.get("at"))))
    except ValueError:
        return None
    # The press's clock says when it decided; IoT Hub's says when the cloud heard. Timings use the latter,
    # because the advisory's own times come from the cloud too.
    ack["receivedAt"] = iso(received)
    return ack


def apply_reported(properties: dict[str, Any], event: ReportedEvent) -> None:
    advisory = properties.get("advisory")
    if "advisory" in event.reported:
        ack = _ack(event.reported["advisory"], advisory, event.at)
        if ack is not None:
            properties["advisory"] = {**advisory, "ack": ack}
    maintenance = event.reported.get("lastMaintenance")
    if isinstance(maintenance, dict) and maintenance.get("at"):
        try:
            at = parse_time(str(maintenance["at"]))
        except ValueError:
            return
        current = properties.get("lastMaintenance") or {}
        if not current.get("at") or parse_time(current["at"]) < at:
            work_order = maintenance.get("workOrder")
            properties["lastMaintenance"] = {
                "at": iso(at),
                "workOrder": work_order if isinstance(work_order, str) else None,
            }


def apply(properties: dict[str, Any], events: Sequence[Event]) -> dict[str, Any]:
    updated = deepcopy(properties)
    for event in events:
        if isinstance(event, TelemetryEvent):
            apply_telemetry(updated, event)
        else:
            apply_reported(updated, event)
    return updated


class Ingestor:
    def __init__(self, store: TwinStore, default_site: str | None = None) -> None:
        self._store = store
        self._default_site = default_site

    def _locate(self, device_id: str, site_id: str | None) -> Twin | None:
        site = site_id or self._default_site
        twin = self._store.get(site, device_id) if site else None
        return twin or self._store.find(device_id)

    def ingest(self, events: Sequence[Event]) -> dict[str, str]:
        by_device: dict[str, list[Event]] = defaultdict(list)
        for event in events:
            by_device[event.device_id].append(event)
        outcomes: dict[str, str] = {}
        for device_id, device_events in by_device.items():
            twin = self._locate(device_id, device_events[0].site_id)
            if twin is None or twin.model != PRESS:
                logger.warning("no press twin for device %s; %d event(s) skipped", device_id, len(device_events))
                outcomes[device_id] = "no twin"
                continue
            written = self._store.update(twin.site_id, twin.id, lambda t, ev=device_events: apply(t.properties, ev))
            outcomes[device_id] = "updated" if written else "unchanged"
        return outcomes
