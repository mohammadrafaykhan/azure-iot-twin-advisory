"""In-memory stand-ins for Cosmos DB, the work order system, and the IoT Hub advisory channel."""

from __future__ import annotations

import copy
import itertools
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from azure.cosmos import exceptions

from twinloop.dtdl import default_models
from twinloop.hubevents import ReportedEvent, TelemetryEvent
from twinloop.store import TwinStore

ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)
SITE = "plant-01"


class FakeContainer:
    """The slice of azure-cosmos ContainerProxy the store uses, with ETags and the two query shapes."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self.writes = 0
        self.conflicts_left = 0
        self._etags = itertools.count(1)

    def _stamp(self, body: dict[str, Any]) -> dict[str, Any]:
        stored = copy.deepcopy(body)
        stored["_etag"] = f'"{next(self._etags)}"'
        self.items[(body["siteId"], body["id"])] = stored
        self.writes += 1
        return copy.deepcopy(stored)

    def read_item(self, item: str, partition_key: str, **kwargs: Any) -> dict[str, Any]:
        try:
            return copy.deepcopy(self.items[(partition_key, item)])
        except KeyError:
            raise exceptions.CosmosResourceNotFoundError(status_code=404, message="not found") from None

    def upsert_item(self, body: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        json.dumps(body)  # documents must be JSON
        return self._stamp(body)

    def replace_item(self, item: str, body: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        current = self.items.get((body["siteId"], item))
        if current is None:
            raise exceptions.CosmosResourceNotFoundError(status_code=404, message="not found")
        if self.conflicts_left or kwargs.get("etag") != current["_etag"]:
            self.conflicts_left = max(0, self.conflicts_left - 1)
            current["_etag"] = f'"{next(self._etags)}"'  # someone else wrote it
            raise exceptions.CosmosAccessConditionFailedError(status_code=412, message="precondition failed")
        return self._stamp(body)

    def query_items(self, query: str, **kwargs: Any):
        if "partition_key" in kwargs:
            return [copy.deepcopy(v) for (site, _), v in sorted(self.items.items()) if site == kwargs["partition_key"]]
        values = {p["name"]: p["value"] for p in kwargs.get("parameters", [])}
        return [
            copy.deepcopy(v)
            for v in self.items.values()
            if v["id"] == values.get("@id") and v.get("kind") == values.get("@kind")
        ]


class FakeCmms:
    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail: str | None = None
        self._numbers = itertools.count(1)

    def _check(self, action: str, advisory: dict[str, Any]) -> None:
        self.calls.append((action, advisory["id"]))
        if self.fail == action:
            raise RuntimeError(f"cmms {action} unavailable")

    def open(self, site_id: str, press_id: str, advisory: dict[str, Any]) -> str:
        self._check("open", advisory)
        existing = self.orders.get(advisory["id"])
        if existing:
            return existing["number"]
        number = f"WO-261124-{next(self._numbers):04d}"
        self.orders[advisory["id"]] = {
            "number": number,
            "status": "open",
            "press": press_id,
            "priority": advisory["priority"],
            "parts": advisory["parts"],
        }
        return number

    def update(self, site_id: str, press_id: str, advisory: dict[str, Any]) -> None:
        self._check("update", advisory)
        self.orders[advisory["id"]].update(priority=advisory["priority"], parts=advisory["parts"])

    def close(self, site_id: str, press_id: str, advisory: dict[str, Any], resolution: str) -> None:
        self._check("close", advisory)
        self.orders[advisory["id"]].update(status="closed", resolution=resolution)


class FakeChannel:
    def __init__(self) -> None:
        self.desired: dict[str, dict[str, Any] | None] = {}
        self.sent: list[tuple[str, int | None]] = []
        self.fail = False

    def send_advisory(self, device_id: str, advisory: dict[str, Any] | None) -> int:
        if self.fail:
            raise RuntimeError("hub unavailable")
        self.desired[device_id] = copy.deepcopy(advisory)
        self.sent.append((device_id, advisory["revision"] if advisory else None))
        return len(self.sent)


class Clock:
    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now += timedelta(seconds=seconds)
        return self.now


def new_store() -> tuple[TwinStore, FakeContainer]:
    container = FakeContainer()
    return TwinStore(container, default_models()), container


def plant_definition() -> dict[str, Any]:
    return json.loads((ROOT / "twins" / "plant.json").read_text(encoding="utf-8"))


def readings(vibration: float = 2.5, temperature: float = 65.0, derate: float = 0.0) -> dict[str, float]:
    return {
        "vibration_mm_s": vibration,
        "temperature_c": temperature,
        "motor_current_a": 12.0,
        "rpm": 1500.0,
        "strokes_per_min": 30.0 * (1 - derate),
    }


def telemetry(device_id: str, at: datetime, sequence: int = 1, derate: float = 0.0, **values: float):
    return TelemetryEvent(device_id, SITE, at, sequence, readings(derate=derate, **values), derate)


def reported(device_id: str, at: datetime, **properties: Any) -> ReportedEvent:
    return ReportedEvent(device_id, SITE, at, None, properties)
