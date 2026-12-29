# ADR 0004: The cloud advises, the press decides

- **Status:** Accepted
- **Date:** 2026-11-24

## Context

A press runs safety interlocks, local operators and a production schedule that the cloud does not
see. A cloud service that commands machines directly also becomes part of the safety case, and it
fails badly when its view is stale.

## Decision

- **Advisories are desired properties, not commands.**
  - The advisor writes an `advisory` desired property on the press's device twin. It holds the
    ID, revision, priority, action text, requested derate, due time and work order number.
  - Desired properties persist, so a press that is offline receives the latest revision when it
    reconnects. Removing the property clears the advisory.
- **The press applies its own policy:**
  - It accepts a derate up to its local limit, 25% by default.
  - It rejects anything beyond that with a reason such as "derate 30% exceeds the local limit of
    25%", and keeps running as it was.
  - It reports its decision as the `advisory` reported property: revision, state, applied derate
    and time.
- **The twin records the answer.**
  - IoT Hub routes reported-property changes to the same queue as telemetry, and ingest stores the
    acknowledgement on the advisory.
  - Repeats (for example after a reconnect) and acknowledgements of older revisions are ignored.
  - `linectl advisories` shows the time from each revision to its acknowledgement.
- **Maintenance is a direct method** (`CompleteMaintenance`, with the work order number). The
  technician's tool calls it once the work is done. The press resets its wear model and reports
  `lastMaintenance`, the evidence the advisor needs before it closes the work order.

## Consequences

- **The cloud cannot stop or slow a press.** At most it can ask:
  - A rejected advisory stays open, its work order stays open, and the rejection is visible in the
    twin.
  - The escalation path runs through people, through the work order, not through the machine.
- Running at 80% is a production cost the press owner accepts locally. The shop floor can tighten
  or loosen the limit without a cloud change.
- An advisory needs a round trip through IoT Hub to be acknowledged. Delivery is tracked
  separately (`deliveredRevision`), so "sent but not yet answered" can be told apart from "not
  sent".
