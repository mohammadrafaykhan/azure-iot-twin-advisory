"""Load the twin graph from a definition file, and present it for operators."""

from __future__ import annotations

from typing import Any

from twinloop.dtdl import TwinError
from twinloop.models import LINE, PRESS, SITE, STOREROOM
from twinloop.store import SiteGraph, Twin, TwinStore
from twinloop.timeutil import parse_time


def load_graph(store: TwinStore, definition: dict[str, Any]) -> dict[str, Any]:
    """Create or update twins and relationships. Runtime properties (condition, advisory) are kept.

    Everything is validated before anything is written, so a bad file changes nothing.
    """
    site_id = definition.get("siteId")
    if not isinstance(site_id, str) or not site_id:
        raise ValueError("definition needs a siteId")
    twins = definition.get("twins") or []
    models: dict[str, str] = {}
    problems: list[str] = []
    for item in twins:
        try:
            store.models.validate_twin(item["model"], item.get("properties") or {})
        except TwinError as exc:
            problems.extend(f"{item.get('id')}: {p}" for p in exc.problems)
        except KeyError:
            problems.append(f"{item.get('id')}: twin needs id and model")
        else:
            if item["id"] in models:
                problems.append(f"{item['id']}: defined twice")
            models[item["id"]] = item["model"]
    for rel in definition.get("relationships") or []:
        source, target = models.get(rel.get("source")), models.get(rel.get("target"))
        if source is None or target is None:
            problems.append(f"relationship {rel}: source and target must be twins in this file")
            continue
        try:
            store.models.validate_relationship(source, rel.get("name", ""), target)
        except TwinError as exc:
            problems.extend(f"{rel['source']} {rel.get('name')}: {p}" for p in exc.problems)
    if problems:
        raise ValueError("; ".join(problems))

    created, updated, unchanged = [], [], []
    written: dict[str, Twin] = {}
    for item in twins:
        properties = item.get("properties") or {}
        existing = store.get(site_id, item["id"])
        if existing is None:
            written[item["id"]] = store.put(Twin(item["id"], site_id, item["model"], dict(properties)))
            created.append(item["id"])
            continue
        if existing.model != item["model"]:
            raise ValueError(f"{item['id']} exists with model {existing.model}")
        merged = {**existing.properties, **properties}
        if merged == existing.properties:
            written[item["id"]] = existing
            unchanged.append(item["id"])
            continue
        written[item["id"]] = store.replace(Twin(existing.id, site_id, existing.model, merged, existing.etag))
        updated.append(item["id"])
    for rel in definition.get("relationships") or []:
        store.relate(site_id, written[rel["source"]], rel["name"], written[rel["target"]])
    return {
        "siteId": site_id,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "relationships": len(definition.get("relationships") or []),
    }


def _press_line(press: Twin) -> str:
    condition = press.get("condition", {})
    readings = condition.get("readings", {})
    parts = [f"{press.id:<9}"]
    if condition:
        parts.append(f"{condition.get('band', '?'):<7} {condition.get('healthIndex', 0):5.1f}")
        parts.append(f"vib {readings.get('vibration_mm_s', 0):.2f} temp {readings.get('temperature_c', 0):.1f}")
        if condition.get("derate"):
            parts.append(f"derate {condition['derate']:.0%}")
    else:
        parts.append("no telemetry yet")
    advisory = press.get("advisory")
    if advisory:
        ack = advisory.get("ack") or {}
        state = ack.get("state", "pending") if ack.get("revision") == advisory.get("revision") else "pending"
        parts.append(
            f"| {advisory['priority']} {advisory.get('workOrder') or '(opening)'} r{advisory['revision']} {state}"
        )
    return "  ".join(parts)


def render(graph: SiteGraph) -> str:
    site = graph.twins.get(graph.site_id)
    if site is None or site.model != SITE:
        return f"site {graph.site_id} has no Site twin (run 'linectl twins load')"
    lines = [f"{site.id}  {site.get('name', '')}"]
    children: list[tuple[str, list[str]]] = []
    for line in graph.targets(site.id, "hasLine"):
        if line.model != LINE:
            continue
        status = line.get("status", {})
        header = f"{line.id}  {line.get('name', '')}  minimum {line.get('minimumPresses')}"
        if status:
            risk = "  CAPACITY AT RISK" if status.get("capacityAtRisk") else ""
            header += f"  available {status.get('availablePresses')}{risk}"
        presses = [_press_line(p) for p in graph.targets(line.id, "contains") if p.model == PRESS]
        children.append((header, presses))
    for room in graph.targets(site.id, "hasStoreroom"):
        if room.model != STOREROOM:
            continue
        reserved: dict[str, int] = {}
        for press in graph.of_model(PRESS):
            advisory = press.get("advisory") or {}
            if advisory.get("parts") == "reserved" and advisory.get("kit"):
                reserved[advisory["kit"]] = reserved.get(advisory["kit"], 0) + 1
        stock = ", ".join(
            f"{kit} {count}" + (f" ({reserved[kit]} reserved)" if reserved.get(kit) else "")
            for kit, count in sorted(room.get("stock", {}).items())
        )
        children.append((f"{room.id}  {stock}", []))
    for index, (header, items) in enumerate(children):
        last = index == len(children) - 1
        lines.append(("└─ " if last else "├─ ") + header)
        for item_index, item in enumerate(items):
            branch = "└─ " if item_index == len(items) - 1 else "├─ "
            lines.append(("   " if last else "│  ") + branch + item)
    return "\n".join(lines)


def _seconds(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    return round((parse_time(end) - parse_time(start)).total_seconds(), 1)


def advisories(graph: SiteGraph) -> list[dict[str, Any]]:
    """Open and most recently resolved advisory per press, with the loop's timings."""
    rows = []
    for press in graph.of_model(PRESS):
        advisory = press.get("advisory")
        if advisory:
            ack = advisory.get("ack") or {}
            rows.append(
                {
                    "press": press.id,
                    "state": "open",
                    "advisory": advisory["id"],
                    "revision": advisory["revision"],
                    "priority": advisory["priority"],
                    "workOrder": advisory.get("workOrder"),
                    "action": advisory["action"],
                    "issuedAt": advisory["issuedAt"],
                    "delivered": advisory.get("deliveredRevision") == advisory["revision"],
                    "ack": ack or None,
                    "secondsToAck": _seconds(
                        advisory.get("revisedAt") or advisory["issuedAt"], ack.get("receivedAt") or ack.get("at")
                    ),
                }
            )
        last = press.get("lastAdvisory")
        if last:
            rows.append(
                {
                    "press": press.id,
                    "state": "resolved",
                    "advisory": last["id"],
                    "priority": last["priority"],
                    "workOrder": last.get("workOrder"),
                    "issuedAt": last["issuedAt"],
                    "revision": last.get("revision"),
                    "secondsToAck": _seconds(last.get("revisedAt") or last["issuedAt"], last.get("acknowledgedAt")),
                    "secondsMaintenanceToResolved": _seconds(last.get("maintainedAt"), last.get("resolvedAt")),
                    "minutesOpen": round((_seconds(last["issuedAt"], last.get("resolvedAt")) or 0) / 60, 1),
                }
            )
    return rows
