"""linectl: operate the press line's twin graph and advisory loop with your Microsoft Entra ID identity.

    linectl devices add <id>... [--site S]     create certificates, register devices, tag their site
    linectl devices list                       hub identities, connection state, desired/reported advisory
    linectl twins load [FILE]                  create or update twins and relationships (twins/plant.json)
    linectl twins show <id>                    one twin and its relationships
    linectl graph [--json]                     the site as a tree: lines, presses, advisories, stock
    linectl advisories                         open and resolved advisories with the loop's timings
    linectl workorders [--status S]            work orders filed by the maintenance-system adapter
    linectl stock <kit> <count>                set the storeroom count for a kit
    linectl maintain <id>                      record maintenance on a press (CompleteMaintenance)
    linectl interval (<id>... | --all) --ms N  set the desired telemetry interval

Results are JSON on stdout (``graph`` prints a tree); errors go to stderr with exit
code 1 (operation failed) or 2 (invalid input or configuration).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from azure.core.exceptions import AzureError, ClientAuthenticationError

from service.certs import ensure_identity, thumbprint, validate_device_id
from service.config import ConfigError, ServiceConfig, load_config
from service.graph import advisories, load_graph, render
from service.workorders import TableWorkOrders, WorkOrderReader
from twinloop.dtdl import TwinError, default_models
from twinloop.hub import HUB_API_VERSION, HUB_SCOPE, HubRegistry
from twinloop.models import PRESS, STOREROOM
from twinloop.rest import ApiError, RestClient
from twinloop.store import Twin, TwinStore

logger = logging.getLogger("linectl")

MAINTENANCE_METHOD = "CompleteMaintenance"
MIN_INTERVAL_MS, MAX_INTERVAL_MS = 1_000, 3_600_000
DEFAULT_GRAPH = Path("twins/plant.json")


@dataclass
class Services:
    hub: HubRegistry
    store: TwinStore
    workorders: WorkOrderReader


ServicesFactory = Callable[[ServiceConfig], AbstractContextManager[Services]]


def _device_id(text: str) -> str:
    try:
        return validate_device_id(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _interval(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected milliseconds as a whole number") from exc
    if not MIN_INTERVAL_MS <= value <= MAX_INTERVAL_MS:
        raise argparse.ArgumentTypeError(f"must be between {MIN_INTERVAL_MS} and {MAX_INTERVAL_MS}")
    return value


def _count(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a whole number") from exc
    if not 0 <= value <= 10_000:
        raise argparse.ArgumentTypeError("must be between 0 and 10000")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="linectl", description="Operate the press line twin graph.")
    parser.add_argument("-v", "--verbose", action="store_true", help="log HTTP requests")
    commands = parser.add_subparsers(dest="command", required=True)

    devices = commands.add_parser("devices", help="device identities").add_subparsers(dest="action", required=True)
    add = devices.add_parser("add", help="create certificates and register devices")
    add.add_argument("device_ids", nargs="+", type=_device_id)
    add.add_argument("--site", help="site twin the devices belong to (default: SITE_ID)")
    add.add_argument("--days", type=int, default=365, help="certificate validity for new devices")
    devices.add_parser("list", help="devices with connection state and advisory properties")

    twins = commands.add_parser("twins", help="the twin graph").add_subparsers(dest="action", required=True)
    load = twins.add_parser("load", help="create or update twins and relationships from a file")
    load.add_argument("file", nargs="?", type=Path, default=DEFAULT_GRAPH)
    show = twins.add_parser("show", help="one twin and its relationships")
    show.add_argument("twin_id")

    graph = commands.add_parser("graph", help="the site as a tree")
    graph.add_argument("--json", action="store_true", help="print every twin as JSON instead")

    commands.add_parser("advisories", help="open and resolved advisories with timings")

    workorders = commands.add_parser("workorders", help="work orders in the maintenance system")
    workorders.add_argument("--status", choices=["open", "closed"])

    stock = commands.add_parser("stock", help="set the storeroom count for a kit")
    stock.add_argument("kit")
    stock.add_argument("count", type=_count)

    maintain = commands.add_parser("maintain", help="record maintenance on a press")
    maintain.add_argument("device_id", type=_device_id)

    interval = commands.add_parser("interval", help="set the desired telemetry interval")
    interval.add_argument("targets", nargs="*", type=_device_id)
    interval.add_argument("--all", action="store_true", help="every press twin in the site")
    interval.add_argument("--ms", type=_interval, required=True)
    return parser


@contextmanager
def _default_services(config: ServiceConfig) -> Iterator[Services]:
    from azure.cosmos import CosmosClient
    from azure.identity import DefaultAzureCredential

    credential = DefaultAzureCredential()
    try:
        cosmos = CosmosClient(config.cosmos_endpoint, credential=credential)
        container = cosmos.get_database_client(config.cosmos_database).get_container_client(config.cosmos_container)
        with RestClient(
            f"https://{config.hub_hostname}", credential, HUB_SCOPE, HUB_API_VERSION, user_agent="linectl/0.1"
        ) as hub:
            yield Services(
                hub=HubRegistry(hub),
                store=TwinStore(container, default_models()),
                workorders=TableWorkOrders(config.storage_account, credential),
            )
    finally:
        credential.close()


def _press(services: Services, config: ServiceConfig, device_id: str) -> Twin:
    twin = services.store.get(config.site_id, device_id)
    if twin is None or twin.model != PRESS:
        raise ValueError(f"{device_id} is not a press twin in {config.site_id} (run 'linectl twins load')")
    return twin


def _execute(args: argparse.Namespace, services: Services, config: ServiceConfig) -> Any:
    site = config.site_id
    if args.command == "devices":
        if args.action == "list":
            return services.hub.list_devices()
        results = []
        for device_id in args.device_ids:
            cert, created = ensure_identity(config.certs_dir, device_id, args.days)
            result = services.hub.register(device_id, thumbprint(cert), {"siteId": args.site or site})
            results.append({**result, "certificate": "created" if created else "existing"})
        return results
    if args.command == "twins":
        if args.action == "load":
            try:
                definition = json.loads(args.file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError(f"cannot read {args.file}: {exc}") from exc
            return load_graph(services.store, definition)
        twin = services.store.get(site, args.twin_id)
        if twin is None:
            raise ValueError(f"no twin {args.twin_id} in {site}")
        graph = services.store.graph(site)
        return {
            "id": twin.id,
            "model": twin.model,
            "properties": twin.properties,
            "relationships": [{"name": r.name, "target": r.target} for r in graph.relationships if r.source == twin.id],
            "incoming": [{"source": r.source, "name": r.name} for r in graph.relationships if r.target == twin.id],
        }
    if args.command == "graph":
        graph = services.store.graph(site)
        if args.json:
            return [{"id": t.id, "model": t.model, "properties": t.properties} for t in graph.twins.values()]
        return render(graph)
    if args.command == "advisories":
        return advisories(services.store.graph(site))
    if args.command == "workorders":
        return services.workorders.list(site, args.status)
    if args.command == "stock":
        rooms = services.store.graph(site).of_model(STOREROOM)
        if not rooms:
            raise ValueError(f"{site} has no storeroom twin")

        def set_count(room: Twin) -> dict[str, Any]:
            return {**room.properties, "stock": {**room.get("stock", {}), args.kit: args.count}}

        written = services.store.update(site, rooms[0].id, set_count)
        stock = (written or rooms[0]).get("stock", {})
        return {"storeroom": rooms[0].id, "stock": stock, "changed": written is not None}
    if args.command == "maintain":
        press = _press(services, config, args.device_id)
        work_order = (press.get("advisory") or {}).get("workOrder")
        payload = {"workOrder": work_order} if work_order else {}
        return {**services.hub.invoke(args.device_id, MAINTENANCE_METHOD, payload), "workOrder": work_order}
    if args.all == bool(args.targets):
        raise ValueError("give device ids or --all, not both")
    targets = [t.id for t in services.store.graph(site).of_model(PRESS)] if args.all else args.targets
    return [services.hub.set_interval(device_id, args.ms) for device_id in targets]


def main(
    argv: Sequence[str] | None = None,
    *,
    config_loader: Callable[[], ServiceConfig] = load_config,
    services_factory: ServicesFactory = _default_services,
) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING, format="%(levelname)s %(name)s %(message)s"
    )
    try:
        config = config_loader()
        with services_factory(config) as services:
            result = _execute(args, services, config)
    except (ConfigError, ValueError, TwinError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ClientAuthenticationError as exc:
        print(f"error: not signed in to Azure ({exc.message}); run 'az login'", file=sys.stderr)
        return 1
    except ApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except AzureError as exc:
        print(f"error: {exc.message or exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print(result if isinstance(result, str) else json.dumps(result, indent=2, default=str, ensure_ascii=False))
    return 0


def _utf8_output() -> None:
    """Emit UTF-8 when piped: Windows otherwise uses the ANSI code page, which has no tree characters."""
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def console() -> None:
    _utf8_output()
    raise SystemExit(main())
