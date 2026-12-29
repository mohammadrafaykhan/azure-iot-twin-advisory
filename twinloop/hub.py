"""IoT Hub registry, device twin and direct-method operations over REST with Entra ID."""

from __future__ import annotations

from typing import Any, Protocol
from urllib.parse import quote

from twinloop.rest import ApiError, Requester, paginate

HUB_SCOPE = "https://iothubs.azure.net/.default"
HUB_API_VERSION = "2021-04-12"
METHOD_TIMEOUT_S = 30
CONNECT_TIMEOUT_S = 15
DEVICE_FIELDS = ("id", "revision", "priority", "faultMode", "action", "derate", "dueBy", "workOrder")


def _id(device_id: str) -> str:
    return quote(device_id, safe="")


def device_advisory(advisory: dict[str, Any]) -> dict[str, Any]:
    """What the press is told: the instruction, not the cloud's bookkeeping."""
    return {name: advisory.get(name) for name in DEVICE_FIELDS}


class AdvisoryChannel(Protocol):
    def send_advisory(self, device_id: str, advisory: dict[str, Any] | None) -> int: ...


class HubRegistry:
    def __init__(self, requester: Requester) -> None:
        self._rest = requester

    def send_advisory(self, device_id: str, advisory: dict[str, Any] | None) -> int:
        """Set (or, with None, remove) the ``advisory`` desired property; returns the desired $version.

        Desired properties persist, so a press that is offline gets the advisory when it reconnects.
        """
        value = device_advisory(advisory) if advisory else None
        twin = self._rest.request(
            "PATCH",
            f"/twins/{_id(device_id)}",
            body={"properties": {"desired": {"advisory": value}}},
            headers={"If-Match": "*"},
        ).body
        return int((((twin or {}).get("properties") or {}).get("desired") or {}).get("$version", 0))

    def register(self, device_id: str, thumbprint: str, tags: dict[str, str]) -> dict[str, Any]:
        """Create the device with a pinned certificate thumbprint, or update it to this one."""
        path = f"/devices/{_id(device_id)}"
        authentication = {
            "type": "selfSigned",
            "x509Thumbprint": {"primaryThumbprint": thumbprint, "secondaryThumbprint": None},
        }
        try:
            existing = self._rest.request("GET", path).body
        except ApiError as exc:
            if exc.status != 404:
                raise
            existing = None
        if existing is None:
            body = {"deviceId": device_id, "status": "enabled", "authentication": authentication}
            self._rest.request("PUT", path, body=body)
            action = "created"
        elif (existing.get("authentication") or {}).get("x509Thumbprint", {}).get("primaryThumbprint") == thumbprint:
            action = "unchanged"
        else:
            body = {**existing, "authentication": authentication}
            self._rest.request("PUT", path, body=body, headers={"If-Match": f'"{existing["etag"]}"'})
            action = "updated"
        if tags:
            self._rest.request("PATCH", f"/twins/{_id(device_id)}", body={"tags": tags}, headers={"If-Match": "*"})
        return {"deviceId": device_id, "identity": action, "thumbprint": thumbprint, "tags": tags}

    def list_devices(self, limit: int = 100) -> list[dict[str, Any]]:
        """Twins plus live connection state from each identity (query results lag behind it)."""
        twins = paginate(self._rest, "/devices/query", {"query": "SELECT * FROM devices"}, 100, limit)
        devices = []
        for twin in twins:
            device_id = twin.get("deviceId", "")
            identity = self._rest.request("GET", f"/devices/{_id(device_id)}").body or {}
            properties = twin.get("properties") or {}
            reported = properties.get("reported") or {}
            desired = properties.get("desired") or {}
            devices.append(
                {
                    "deviceId": device_id,
                    "connectionState": identity.get("connectionState"),
                    "tags": twin.get("tags") or {},
                    "advisoryDesired": (desired.get("advisory") or {}).get("id"),
                    "advisoryReported": reported.get("advisory"),
                    "lastMaintenance": reported.get("lastMaintenance"),
                }
            )
        return devices

    def set_interval(self, device_id: str, interval_ms: int) -> dict[str, Any]:
        body = {"properties": {"desired": {"telemetryIntervalMs": interval_ms}}}
        twin = self._rest.request("PATCH", f"/twins/{_id(device_id)}", body=body, headers={"If-Match": "*"}).body
        desired = ((twin or {}).get("properties") or {}).get("desired") or {}
        return {
            "deviceId": device_id,
            "desired": desired.get("telemetryIntervalMs"),
            "version": desired.get("$version"),
        }

    def invoke(self, device_id: str, method: str, payload: Any = None) -> dict[str, Any]:
        body = {
            "methodName": method,
            "payload": payload,
            "responseTimeoutInSeconds": METHOD_TIMEOUT_S,
            "connectTimeoutInSeconds": CONNECT_TIMEOUT_S,
        }
        result = self._rest.request("POST", f"/twins/{_id(device_id)}/methods", body=body).body or {}
        return {
            "deviceId": device_id,
            "method": method,
            "status": result.get("status"),
            "payload": result.get("payload"),
        }
