# ADR 0002: Level-triggered reconciliation from the change feed

- **Status:** Accepted
- **Date:** 2026-11-24

## Context

The advisor reacts to changes in the twin graph: a press changes band, a press acknowledges, a
kit arrives, a technician finishes. Each reaction touches several systems: the maintenance
system, the twin graph, IoT Hub, and sometimes the storeroom. Any of those calls can fail.

The Cosmos DB change feed (latest-version mode) delivers the current version of each changed
document, not every intermediate change. A burst of writes can arrive as one item.

## Decision

- **Treat every change as "look at the site again".** The advise function collects the site IDs in
  the batch and reconciles each whole site. It compares what the engine decides with what the twins
  say, and acts on the difference. Missing an intermediate version therefore loses nothing.
- **Make every step idempotent:**
  - **Advisory ID:** derived from the press and the moment it left the healthy band. Retrying an
    issue never opens a second work order, because the Logic App returns the existing one for a
    known advisory ID.
  - **Work order twin:** created only if absent.
  - **Press twin:** written last and conditionally. An issue is recorded only if the press has no
    other advisory; a revision only if its number is newer.
  - **Delivery:** tracked by `deliveredRevision`. An advisory revision is pushed to the press until
    the twin records that it was delivered.
  - **Kit consumption:** the storeroom keeps the numbers of the recent work orders that used a kit,
    so a close that is retried after a failure never takes a second one.
- **Contain failures to one press.** An exception while acting on one press is logged with its
  stack and the reconciler moves on. Telemetry arrives every minute and changes the press's twin,
  which triggers the next attempt. No separate retry queue is needed.
- **Converge to quiet.** A reconcile that finds nothing to do writes nothing; line status is
  written only when its counts change. So the advisor's own writes, which also reach the change
  feed, stop after one extra pass.

## Consequences

- The tests run the whole loop against in-memory fakes and inject failures at each step:
  - the work-order call;
  - delivery to the press;
  - delivery during a close.

  Each time, the next reconcile completes the work with no duplicate work order and no second
  kit taken.
- A failure is retried at the telemetry interval (one minute), not immediately. An outage of the
  maintenance system delays work orders by minutes, which is acceptable for advisories measured in
  hours.
- One lease covers the site's partition, so a site is reconciled by one function instance at a
  time. ETags still guard the twins against the ingest function's concurrent writes.
