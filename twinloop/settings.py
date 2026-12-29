"""Function app settings from the environment (app settings in Azure)."""

from __future__ import annotations

import os
from dataclasses import dataclass


class SettingsError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    cosmos_endpoint: str
    cosmos_database: str
    cosmos_container: str
    hub_hostname: str
    cmms_url: str
    site_id: str | None
    client_id: str | None


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SettingsError(f"app setting {name} is not set")
    return value


def load_settings() -> Settings:
    return Settings(
        cosmos_endpoint=_required("COSMOS_ENDPOINT"),
        cosmos_database=os.getenv("COSMOS_DATABASE", "twins"),
        cosmos_container=os.getenv("COSMOS_CONTAINER", "twins"),
        hub_hostname=_required("IOTHUB_HOSTNAME").removeprefix("https://").rstrip("/"),
        cmms_url=_required("CMMS_URL"),
        site_id=os.getenv("SITE_ID") or None,
        client_id=os.getenv("AZURE_CLIENT_ID") or None,
    )
