# ADR 0001: A DTDL twin graph on Cosmos DB

- **Status:** Accepted
- **Date:** 2026-11-24

## Context

The advisory loop needs a model of the plant: which presses make up a line, how many the line
needs, what the storeroom holds, and which work orders are open. Decisions about one press depend
on its neighbours in that graph. Azure Digital Twins is the managed service for this.

The subscription can deploy only to Central India, South Central India, UAE North, Malaysia West
and Poland Central. Azure Digital Twins is offered in none of them; a validation deployment was
refused by the subscription's region policy.

## Decision

Keep the Azure Digital Twins programming model and store the graph in **Azure Cosmos DB for
NoSQL (serverless)** in Central India:

- **Models are DTDL v3** (`models/`): Site, Line, Press, Storeroom and WorkOrder, with
  properties, telemetry, commands and relationships. They use enums, objects, maps, arrays and a
  reusable schema.
- **A validator** (`twinloop/dtdl.py`) checks the models when they load, and checks every twin
  and relationship before it is written:
  - unknown properties, wrong types and invalid enum values are refused;
  - a relationship is refused when its target model is wrong, or when it would exceed its
    `maxMultiplicity`.
- **Twins and relationships share one container**, partitioned by site:
  - Twins: `{id, siteId, kind: "twin", model, properties}`.
  - Relationships: `{id: "source:name:target", siteId, kind: "relationship", …}`.
  - Reading a whole site is one single-partition query.
- **Read-modify-write uses the document ETag.** `TwinStore.update` retries on a conflict, so the
  two functions writing the same press twin never overwrite each other.
- **The change feed is the event route.** Any change in a site triggers the advise function, as an
  Azure Digital Twins event route to an Azure Function would. Change feed checkpoints live in a
  `leases` container.
- **Data-plane access uses Entra ID only:** local auth is disabled, and the function's identity and
  the operator hold *Cosmos DB Built-in Data Contributor*.

## Consequences

- The DTDL models, twin IDs and relationship names would move to Azure Digital Twins unchanged.
  The store, the queries and the event route would be replaced by its API, its query language and
  an event route.
- Graph queries are simple because a site's graph is small: the advisor reads the whole partition
  and walks it in memory. A site with thousands of twins would need indexed queries per
  relationship instead.
- The validator covers the subset of DTDL the models use. `extends`, components, semantic types
  and units are refused rather than half-supported.
- Serverless Cosmos DB bills per request unit, a few cents a day at this volume, with no
  provisioned throughput to pay for while idle.
