# ADR 0003: Advisory rules from the twin graph

- **Status:** Accepted
- **Date:** 2026-11-24

## Context

A threshold on one press's vibration says something is wrong. It does not say how urgent the fix
is, whether the parts are there, or what the line loses while the press is down. Those answers
come from the press's neighbours in the graph.

## Decision

**Condition (ingest).** Each reading gives a health index from 100 (normal) to 0 (alarm limit),
taking the worse of two scores:
- **Vibration**, using the ISO 10816-3 zone boundaries: 2.8 mm/s scores 0 and 7.1 mm/s scores 1.
- **Temperature**: 75 °C scores 0 and 95 °C scores 1.

The band (healthy ≥ 60, watch ≥ 25, act below) changes only after two consecutive readings agree.
Moving back to a better band needs the index 5 points clear of the boundary. The dominant
indicator names the fault mode: vibration means the bearing, temperature means the cooling
circuit.

**Decision (advise), for a press that leaves the healthy band:**

| Input from the graph | Effect |
|---|---|
| Band | watch → P3, act → P2 |
| Press criticality | `high` raises one level |
| Line → other presses → their condition | If fewer than the line's `minimumPresses` would still run (reporting in the last 10 minutes and not in act), the advisory is P1 and says so |
| Site → storeroom → kit for the fault mode | `reserved` if a kit is free after other open advisories' reservations; otherwise `order`, with the lead time |

- **Response window:** P1 within 4 h, P2 within 24 h, P3 within 72 h.
- **Derate:** the act band asks the press to run at 80% until the work is done. A derated press
  wears at half the rate.

**Open advisories only escalate:**
- Priority and derate only rise.
- An ordered kit becomes reserved when stock arrives.
- Each change is a new revision of the same advisory and the same work order.
- Nothing relaxes on its own, so the floor never gets a P1 followed by a P3 for the same fault
  while a press hovers near a boundary.

**Resolution** needs both:
- a maintenance report after the advisory was issued;
- healthy telemetry after that.

Healthy readings without maintenance keep the advisory open.

## Consequences

- **Context changes the advice.** The same vibration gives different advice on different days:
  - a P3 when the line has spare capacity and a kit on the shelf;
  - a P1 with "order bearing-kit (lead time 3 d)" when a sibling press is already down and its
    advisory holds the only kit.
- **Kits:**
  - Reservations are derived from open advisories, so nothing has to be released when an
    advisory is revised.
  - Stock goes down once, when the work order closes.
- The rules are plain code over plain data (`twinloop/engine.py`, no I/O) and are tested case by
  case.
- The thresholds are fixed for this press type. A fleet with several asset types would carry the
  limits on each model or twin.
