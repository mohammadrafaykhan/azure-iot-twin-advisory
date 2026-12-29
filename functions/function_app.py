"""Azure Functions entry points (Python v2 model). The logic lives in ``twinloop``.

* ``ingest``  Service Bus trigger: telemetry and reported-property changes routed by IoT Hub
              → press twins (condition, acknowledgements, maintenance).
* ``advise``  Cosmos DB change feed trigger: any twin change → reconcile that site
              (advisories, work orders, desired properties, line status).

Clients are created on first use, not at import, so a configuration problem shows up
as a failed invocation in the logs instead of the host failing to index the functions.
All of them authenticate as the app's user-assigned managed identity.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from functools import cache
from typing import Any, List  # noqa: UP035 (List: the worker rejects list[...] annotations)

import azure.functions as func
from azure.core.credentials import TokenCredential
from azure.cosmos import CosmosClient
from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

from twinloop.cmms import LogicAppCmms
from twinloop.dtdl import default_models
from twinloop.hub import HUB_API_VERSION, HUB_SCOPE, HubRegistry
from twinloop.hubevents import Event, InvalidEvent, parse
from twinloop.ingest import Ingestor
from twinloop.reconcile import Reconciler
from twinloop.rest import RestClient
from twinloop.settings import Settings, load_settings
from twinloop.store import TwinStore

app = func.FunctionApp()
logger = logging.getLogger("twinloop.functions")
# The Azure SDKs log every HTTP request and response at INFO, which would flood Application Insights.
logging.getLogger("azure").setLevel(logging.WARNING)


@cache
def _settings() -> Settings:
    return load_settings()


@cache
def _credential() -> TokenCredential:
    client_id = _settings().client_id
    return ManagedIdentityCredential(client_id=client_id) if client_id else DefaultAzureCredential()


@cache
def _store() -> TwinStore:
    settings = _settings()
    client = CosmosClient(settings.cosmos_endpoint, credential=_credential())
    container = client.get_database_client(settings.cosmos_database).get_container_client(settings.cosmos_container)
    return TwinStore(container, default_models())


@cache
def _reconciler() -> Reconciler:
    settings = _settings()
    hub = RestClient(f"https://{settings.hub_hostname}", _credential(), HUB_SCOPE, HUB_API_VERSION)
    return Reconciler(_store(), LogicAppCmms(settings.cmms_url, _credential()), HubRegistry(hub))


def to_events(messages: list[Any]) -> list[Event]:
    events: list[Event] = []
    for message in messages:
        metadata = getattr(message, "metadata", None) or {}
        properties: dict[str, Any] = {}
        for source in (
            metadata.get("UserProperties"),
            metadata.get("ApplicationProperties"),
            message.user_properties,
            message.application_properties,
        ):
            if isinstance(source, dict):
                properties.update(source)
        try:
            events.append(parse(message.get_body(), properties, message.enqueued_time_utc or datetime.now(UTC)))
        except InvalidEvent as exc:
            logger.warning(
                "skipping message %s: %s (properties %s; metadata %s)",
                message.message_id,
                exc,
                sorted(properties),
                sorted(metadata),
            )
    return events


@app.function_name("ingest")
@app.service_bus_queue_trigger(
    arg_name="messages",
    connection="ServiceBusConnection",
    queue_name="%HUB_EVENTS_QUEUE%",
    cardinality=func.Cardinality.MANY,
)
def ingest(messages: List[func.ServiceBusMessage]) -> None:  # noqa: UP006
    events = to_events(messages)
    outcomes = Ingestor(_store(), _settings().site_id).ingest(events)
    logger.info("applied %d of %d messages: %s", len(events), len(messages), outcomes)


@app.function_name("advise")
@app.cosmos_db_trigger(
    arg_name="documents",
    connection="CosmosConnection",
    database_name="%COSMOS_DATABASE%",
    container_name="%COSMOS_CONTAINER%",
    lease_container_name="leases",
    create_lease_container_if_not_exists=False,
)
def advise(documents: func.DocumentList) -> None:
    sites = sorted({doc.get("siteId") for doc in documents if doc.get("siteId")})
    for site in sites:
        actions = _reconciler().reconcile(site)
        if actions:
            logger.info("reconciled %s: %s", site, "; ".join(actions))
