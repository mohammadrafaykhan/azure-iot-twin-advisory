"""Advisory decisions from the twin graph. Pure: no I/O, the clock is passed in.

For one press the engine looks at its condition and, through the graph, at the
other presses on its line (can the line keep its minimum while this press is
down?) and at the storeroom (is a kit free, or must one be ordered?). It answers
with one of: nothing to do, issue an advisory, revise the open one, or resolve it.

An open advisory only gets more urgent: priority rises, derate rises, an ordered
kit becomes reserved. It never relaxes on its own, so the shop floor is not sent
contradicting instructions while a press hovers near a boundary. It is resolved
only by maintenance: a maintenance report after the advisory, followed by healthy
telemetry.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from twinloop.store import Twin
from twinloop.timeutil import iso, parse_time

FAULT_MODES = {"vibration": "bearing", "temperature": "cooling"}
ACTIONS = {"bearing": "Replace the main bearing", "cooling": "Service the cooling circuit"}
WINDOWS = {"P1": timedelta(hours=4), "P2": timedelta(hours=24), "P3": timedelta(hours=72)}
ACT_DERATE = 0.2
ONLINE_WITHIN = timedelta(minutes=10)

Kind = Literal["none", "issue", "revise", "resolve"]


@dataclass(frozen=True)
class Decision:
    kind: Kind
    reason: str
    advisory: dict[str, Any] | None = None


@dataclass(frozen=True)
class Proposal:
    priority: str
    fault_mode: str
    derate: float
    kit: str | None
    parts: str
    lead_days: int | None
    capacity_at_risk: bool
    available_others: int
    minimum: int | None


def rank(priority: str) -> int:
    return int(priority[1:])


def available(press: Twin, now: datetime) -> bool:
    """Running and expected to keep running: reporting recently and not in the act band."""
    condition = press.get("condition", {})
    last = condition.get("lastTelemetry")
    return bool(last) and now - parse_time(last) <= ONLINE_WITHIN and condition.get("band") != "act"


def line_status(presses: list[Twin], minimum: int | None, now: datetime) -> dict[str, Any]:
    count = sum(available(p, now) for p in presses)
    return {"availablePresses": count, "capacityAtRisk": minimum is not None and count < minimum}


def advisory_id(press_id: str, since: str) -> str:
    """Stable for one episode of degradation, so a retried issue never opens a second work order."""
    return f"adv-{press_id}-{parse_time(since).strftime('%Y%m%dT%H%M%S')}"


def _propose(
    press: Twin,
    siblings: list[Twin],
    minimum: int | None,
    storeroom: dict[str, Any],
    reserved_elsewhere: Counter[str],
    now: datetime,
) -> Proposal:
    condition = press.get("condition", {})
    band = condition.get("band")
    fault_mode = FAULT_MODES.get(condition.get("indicator", "vibration"), "bearing")
    kit = (storeroom.get("kitFor") or {}).get(fault_mode)
    free = (storeroom.get("stock") or {}).get(kit, 0) - reserved_elsewhere[kit] if kit else 0
    parts = "none" if kit is None else ("reserved" if free > 0 else "order")
    others = sum(available(s, now) for s in siblings)
    at_risk = minimum is not None and others < minimum
    level = 2 if band == "act" else 3
    if press.get("criticality") == "high":
        level -= 1
    if at_risk:
        level = 1
    return Proposal(
        priority=f"P{max(1, level)}",
        fault_mode=fault_mode,
        derate=ACT_DERATE if band == "act" else 0.0,
        kit=kit,
        parts=parts,
        lead_days=(storeroom.get("leadTimeDays") or {}).get(kit) if kit else None,
        capacity_at_risk=at_risk,
        available_others=others,
        minimum=minimum,
    )


def describe(press_id: str, fault_mode: str, priority: str, derate: float, proposal: Proposal, parts: str) -> str:
    hours = int(WINDOWS[priority].total_seconds() // 3600)
    sentences = [f"{ACTIONS.get(fault_mode, 'Inspect')} on {press_id} within {hours} h"]
    if derate > 0:
        sentences.append(f"run at {round((1 - derate) * 100)}% rate until then")
    if parts == "reserved":
        sentences.append(f"{proposal.kit} reserved")
    elif parts == "order":
        lead = f" (lead time {proposal.lead_days} d)" if proposal.lead_days is not None else ""
        sentences.append(f"order {proposal.kit}{lead}")
    if proposal.capacity_at_risk:
        sentences.append(
            f"line below minimum while it is down ({proposal.available_others} of {proposal.minimum} presses)"
        )
    return "; ".join(sentences) + "."


def decide(
    press: Twin,
    *,
    siblings: list[Twin],
    minimum: int | None,
    storeroom: dict[str, Any] | None,
    reserved_elsewhere: Counter[str],
    now: datetime,
) -> Decision:
    condition = press.get("condition", {})
    band = condition.get("band", "healthy")
    advisory = press.get("advisory")

    if advisory:
        maintenance = press.get("lastMaintenance", {})
        maintained = bool(maintenance.get("at")) and parse_time(maintenance["at"]) > parse_time(advisory["issuedAt"])
        if band == "healthy":
            if maintained:
                return Decision("resolve", "maintained and healthy again")
            return Decision("none", "healthy but not yet maintained; advisory stays open")
        if maintained:
            return Decision("none", "maintained; waiting for healthy telemetry")
        proposal = _propose(press, siblings, minimum, storeroom or {}, reserved_elsewhere, now)
        revised = dict(advisory)
        changes = []
        if rank(proposal.priority) < rank(advisory["priority"]):
            revised["priority"] = proposal.priority
            due = min(parse_time(advisory["dueBy"]), now + WINDOWS[proposal.priority])
            revised["dueBy"] = iso(due)
            changes.append(f"priority {advisory['priority']}→{proposal.priority}")
        if proposal.derate > advisory.get("derate", 0.0):
            revised["derate"] = proposal.derate
            changes.append(f"derate {proposal.derate:.0%}")
        if advisory.get("parts") == "order" and proposal.parts == "reserved":
            revised["parts"] = "reserved"
            changes.append(f"{proposal.kit} now reserved")
        if proposal.capacity_at_risk and not advisory.get("capacityAtRisk"):
            revised["capacityAtRisk"] = True
            changes.append("line capacity at risk")
        if not changes:
            return Decision("none", "advisory is current")
        revised["action"] = describe(
            press.id,
            advisory["faultMode"],
            revised["priority"],
            revised.get("derate", 0.0),
            proposal,
            revised.get("parts", "none"),
        )
        revised["revision"] = advisory["revision"] + 1
        revised["revisedAt"] = iso(now)
        return Decision("revise", ", ".join(changes), revised)

    if band == "healthy" or not condition.get("since"):
        return Decision("none", "healthy")
    proposal = _propose(press, siblings, minimum, storeroom or {}, reserved_elsewhere, now)
    advisory = {
        "id": advisory_id(press.id, condition["since"]),
        "revision": 1,
        "priority": proposal.priority,
        "faultMode": proposal.fault_mode,
        "action": describe(press.id, proposal.fault_mode, proposal.priority, proposal.derate, proposal, proposal.parts),
        "derate": proposal.derate,
        "dueBy": iso(now + WINDOWS[proposal.priority]),
        "kit": proposal.kit,
        "parts": proposal.parts,
        "capacityAtRisk": proposal.capacity_at_risk,
        "issuedAt": iso(now),
        "deliveredRevision": 0,
    }
    return Decision("issue", f"{band} on {condition.get('indicator')}", advisory)
