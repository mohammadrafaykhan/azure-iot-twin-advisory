"""Make a site's twins, work orders and devices agree with the engine's decisions.

Level-triggered: any change in a site (new telemetry, an acknowledgement, a stock
count) means "look at the whole site again". Each step is idempotent, so a run
that fails halfway is completed by the next one:

* issue    open the work order (idempotent on the advisory ID), mirror it as a
           WorkOrder twin, then record the advisory on the press twin
* revise   update the work order, then the advisory
* resolve  close the work order, consume the reserved kit once, clear the
           press's desired advisory, then archive the advisory on the twin
* deliver  push any advisory revision the press has not been sent yet

A failure in one press is logged and does not stop the others; the next change
in the site (telemetry arrives every minute) retries it.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from typing import Any

from twinloop.cmms import Cmms
from twinloop.engine import Decision, decide, line_status
from twinloop.hub import AdvisoryChannel
from twinloop.models import LINE, PRESS, STOREROOM, WORK_ORDER
from twinloop.store import SiteGraph, Twin, TwinStore
from twinloop.timeutil import iso, utcnow

logger = logging.getLogger("twinloop.reconcile")
CONSUMED_HISTORY = 20
REVISED_FIELDS = ("priority", "derate", "dueBy", "parts", "capacityAtRisk", "action", "revision", "revisedAt")


def work_order_twin_id(number: str) -> str:
    return number.lower()


def _order(press: Twin) -> tuple[int, str, str]:
    advisory = press.get("advisory")
    if advisory:
        return 0, advisory.get("issuedAt", ""), press.id
    return 1, press.get("condition", {}).get("since") or "", press.id


def _reserved(presses: list[Twin]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for press in presses:
        advisory = press.get("advisory")
        if advisory and advisory.get("parts") == "reserved" and advisory.get("kit"):
            counts[advisory["kit"]] += 1
    return counts


class Reconciler:
    def __init__(
        self,
        store: TwinStore,
        cmms: Cmms,
        channel: AdvisoryChannel,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._store = store
        self._cmms = cmms
        self._channel = channel
        self._clock = clock

    # ------------------------------------------------------------------ site

    def reconcile(self, site_id: str) -> list[str]:
        graph = self._store.graph(site_id)
        now = self._clock()
        storeroom = self._storeroom(graph)
        current: dict[str, Twin] = {t.id: t for t in graph.of_model(PRESS)}
        reserved = _reserved(list(current.values()))
        log: list[str] = []
        for line in graph.of_model(LINE):
            members = [p.id for p in graph.targets(line.id, "contains") if p.model == PRESS]
            minimum = line.get("minimumPresses")
            for press_id in sorted(members, key=lambda i: _order(current[i])):
                press = current[press_id]
                own = press.get("advisory") or {}
                elsewhere = reserved.copy()
                if own.get("parts") == "reserved" and own.get("kit"):
                    elsewhere[own["kit"]] -= 1
                decision = decide(
                    press,
                    siblings=[current[i] for i in members if i != press_id],
                    minimum=minimum,
                    storeroom=storeroom.properties if storeroom else None,
                    reserved_elsewhere=elsewhere,
                    now=now,
                )
                if decision.kind == "none":
                    continue
                try:
                    updated = self._act(site_id, press, decision, storeroom, now)
                except Exception:
                    logger.exception(
                        "could not %s advisory for %s; the next change in %s retries", decision.kind, press_id, site_id
                    )
                    continue
                log.append(f"{decision.kind} {press_id}: {decision.reason}")
                if updated is not None:
                    current[press_id] = updated
                    reserved = _reserved(list(current.values()))
                if decision.kind == "resolve" and storeroom is not None:
                    storeroom = self._store.get(site_id, storeroom.id) or storeroom
            self._update_line(site_id, line, [current[i] for i in members], minimum, now, log)
        for press in sorted(current.values(), key=lambda t: t.id):
            try:
                if self._deliver(site_id, press):
                    log.append(f"deliver {press.id}: revision {press.get('advisory', {}).get('revision')}")
            except Exception:
                logger.exception("could not deliver the advisory to %s; the next change retries", press.id)
        return log

    def _storeroom(self, graph: SiteGraph) -> Twin | None:
        linked = graph.targets(graph.site_id, "hasStoreroom")
        rooms = linked or graph.of_model(STOREROOM)
        return rooms[0] if rooms else None

    def _act(self, site_id: str, press: Twin, decision: Decision, storeroom: Twin | None, now: datetime) -> Twin | None:
        if decision.kind == "issue":
            return self._issue(site_id, press, decision.advisory or {}, now)
        if decision.kind == "revise":
            return self._revise(site_id, press, decision.advisory or {})
        return self._resolve(site_id, press, storeroom, now)

    # ------------------------------------------------------------------ actions

    def _issue(self, site_id: str, press: Twin, advisory: dict[str, Any], now: datetime) -> Twin | None:
        number = self._cmms.open(site_id, press.id, advisory)
        work_order_id = work_order_twin_id(number)
        work_order = self._store.get(site_id, work_order_id)
        if work_order is None:
            work_order = self._store.put(
                Twin(
                    work_order_id,
                    site_id,
                    WORK_ORDER,
                    {
                        "number": number,
                        "status": "open",
                        "priority": advisory["priority"],
                        "pressId": press.id,
                        "advisoryId": advisory["id"],
                        "faultMode": advisory["faultMode"],
                        "kit": advisory.get("kit"),
                        "parts": advisory.get("parts"),
                        "openedAt": iso(now),
                    },
                )
            )
        self._store.relate(site_id, press, "hasWorkOrder", work_order)

        def record(twin: Twin) -> dict[str, Any] | None:
            existing = twin.get("advisory")
            if existing and existing.get("id") != advisory["id"]:
                return None
            if existing and existing.get("workOrder"):
                return None
            return {**twin.properties, "advisory": {**advisory, "workOrder": number}}

        updated = self._store.update(site_id, press.id, record)
        logger.warning(
            "ADVISORY issued %s %s %s for %s: %s",
            advisory["id"],
            advisory["priority"],
            number,
            press.id,
            advisory["action"],
        )
        return updated

    def _revise(self, site_id: str, press: Twin, revised: dict[str, Any]) -> Twin | None:
        number = revised.get("workOrder")
        self._cmms.update(site_id, press.id, revised)
        if number:
            self._store.update(
                site_id,
                work_order_twin_id(number),
                lambda t: {**t.properties, "priority": revised["priority"], "parts": revised.get("parts")},
            )

        def record(twin: Twin) -> dict[str, Any] | None:
            existing = twin.get("advisory")
            if not existing or existing.get("id") != revised["id"] or existing["revision"] >= revised["revision"]:
                return None
            merged = {**existing, **{name: revised.get(name) for name in REVISED_FIELDS}}
            return {**twin.properties, "advisory": merged}

        updated = self._store.update(site_id, press.id, record)
        logger.warning(
            "ADVISORY revised %s r%d %s for %s: %s",
            revised["id"],
            revised["revision"],
            revised["priority"],
            press.id,
            revised["action"],
        )
        return updated

    def _resolve(self, site_id: str, press: Twin, storeroom: Twin | None, now: datetime) -> Twin | None:
        advisory = press.get("advisory")
        maintenance = press.get("lastMaintenance", {})
        number = advisory.get("workOrder")
        self._cmms.close(site_id, press.id, advisory, resolution=f"maintained at {maintenance.get('at')}")
        if number:
            self._store.update(
                site_id,
                work_order_twin_id(number),
                lambda t: {**t.properties, "status": "closed", "closedAt": t.get("closedAt") or iso(now)},
            )
            if storeroom is not None and advisory.get("parts") == "reserved" and advisory.get("kit"):
                self._store.update(site_id, storeroom.id, lambda t: _consume(t, advisory["kit"], number))
        self._channel.send_advisory(press.id, None)

        def archive(twin: Twin) -> dict[str, Any] | None:
            existing = twin.get("advisory")
            if not existing or existing.get("id") != advisory["id"]:
                return None
            summary = {
                "id": existing["id"],
                "priority": existing["priority"],
                "workOrder": number,
                "issuedAt": existing["issuedAt"],
                "revision": existing["revision"],
                "revisedAt": existing.get("revisedAt") or existing["issuedAt"],
                "acknowledgedAt": (existing.get("ack") or {}).get("receivedAt")
                or (existing.get("ack") or {}).get("at"),
                "maintainedAt": maintenance.get("at"),
                "resolvedAt": iso(now),
            }
            return {**twin.properties, "advisory": None, "lastAdvisory": summary}

        updated = self._store.update(site_id, press.id, archive)
        logger.warning("ADVISORY resolved %s %s for %s", advisory["id"], number, press.id)
        return updated

    def _deliver(self, site_id: str, press: Twin) -> bool:
        advisory = press.get("advisory")
        if not advisory or not advisory.get("workOrder"):
            return False
        revision = advisory["revision"]
        if advisory.get("deliveredRevision") == revision:
            return False
        self._channel.send_advisory(press.id, advisory)

        def mark(twin: Twin) -> dict[str, Any] | None:
            existing = twin.get("advisory")
            if not existing or existing.get("id") != advisory["id"] or existing.get("revision") != revision:
                return None
            return {**twin.properties, "advisory": {**existing, "deliveredRevision": revision}}

        self._store.update(site_id, press.id, mark)
        return True

    def _update_line(
        self, site_id: str, line: Twin, presses: list[Twin], minimum: int | None, now: datetime, log: list[str]
    ) -> None:
        status = line_status(presses, minimum, now)
        previous = line.get("status", {})
        if all(previous.get(key) == value for key, value in status.items()):
            return
        self._store.update(site_id, line.id, lambda t: {**t.properties, "status": {**status, "updatedAt": iso(now)}})
        log.append(f"line {line.id}: {status['availablePresses']} available, at risk {status['capacityAtRisk']}")


def _consume(storeroom: Twin, kit: str, number: str) -> dict[str, Any] | None:
    consumed = list(storeroom.get("consumedBy", []))
    if number in consumed:
        return None
    stock = dict(storeroom.get("stock", {}))
    stock[kit] = max(0, stock.get(kit, 0) - 1)
    return {**storeroom.properties, "stock": stock, "consumedBy": [*consumed, number][-CONSUMED_HISTORY:]}
