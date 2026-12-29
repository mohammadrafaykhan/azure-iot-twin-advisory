"""Client for the maintenance-system adapter: a Logic App that files work orders.

The Logic App's request trigger accepts only Microsoft Entra ID tokens: its
authorization policy pins the issuer, the audience, and the advisor's managed
identity, and shared access signatures are disabled, so the trigger URL carries
no secret. Every call is idempotent on the advisory ID: opening twice returns the
same work order number.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from azure.core import PipelineClient
from azure.core.credentials import TokenCredential
from azure.core.pipeline.policies import (
    BearerTokenCredentialPolicy,
    HeadersPolicy,
    RetryPolicy,
    UserAgentPolicy,
)
from azure.core.rest import HttpRequest

logger = logging.getLogger("twinloop.cmms")

# The double slash keeps the trailing slash in the token audience ("https://management.azure.com/"),
# which is what the Logic App's authorization policy pins.
TOKEN_SCOPE = "https://management.azure.com//.default"


class CmmsError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"work order system answered {status}: {message}")
        self.status = status


class Cmms(Protocol):
    def open(self, site_id: str, press_id: str, advisory: dict[str, Any]) -> str: ...
    def update(self, site_id: str, press_id: str, advisory: dict[str, Any]) -> None: ...
    def close(self, site_id: str, press_id: str, advisory: dict[str, Any], resolution: str) -> None: ...


def request_body(action: str, site_id: str, press_id: str, advisory: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "action": action,
        "siteId": site_id,
        "advisoryId": advisory["id"],
        "pressId": press_id,
        "priority": advisory["priority"],
        "faultMode": advisory["faultMode"],
        "summary": advisory["action"],
        "kit": advisory.get("kit") or "",
        "parts": advisory.get("parts", "none"),
        "dueBy": advisory["dueBy"],
        "revision": advisory["revision"],
        **extra,
    }


class LogicAppCmms:
    def __init__(self, url: str, credential: TokenCredential, **kwargs: Any) -> None:
        if not url.startswith("https://"):
            raise ValueError("CMMS_URL must be an https URL")
        if "sig=" in url:
            raise ValueError("CMMS_URL must not carry a shared access signature")
        self._url = url
        self._client = PipelineClient(
            url,
            policies=[
                HeadersPolicy({"Accept": "application/json"}),
                UserAgentPolicy("twinloop/0.1"),
                RetryPolicy(retry_total=3),
                BearerTokenCredentialPolicy(credential, TOKEN_SCOPE),
            ],
            **kwargs,
        )

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        response = self._client.send_request(HttpRequest("POST", self._url, json=body))
        try:
            payload = response.json() if response.text() else {}
        except ValueError:
            payload = {"error": response.text()[:200]}
        if response.status_code >= 300:
            message = payload.get("error") if isinstance(payload, dict) else None
            raise CmmsError(response.status_code, str(message or response.reason))
        return payload if isinstance(payload, dict) else {}

    def open(self, site_id: str, press_id: str, advisory: dict[str, Any]) -> str:
        payload = self._post(request_body("open", site_id, press_id, advisory))
        number = payload.get("workOrder")
        if not isinstance(number, str) or not number:
            raise CmmsError(502, "no work order number in the response")
        return number

    def update(self, site_id: str, press_id: str, advisory: dict[str, Any]) -> None:
        self._post(request_body("update", site_id, press_id, advisory))

    def close(self, site_id: str, press_id: str, advisory: dict[str, Any], resolution: str) -> None:
        try:
            self._post(request_body("close", site_id, press_id, advisory, resolution=resolution))
        except CmmsError as exc:
            if exc.status != 404:
                raise
            logger.warning("no work order on file for %s; treating it as closed", advisory["id"])

    def close_client(self) -> None:
        self._client.close()
