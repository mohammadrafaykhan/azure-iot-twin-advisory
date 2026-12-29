# Azure IoT Twin Advisory: A Digital Twin That Closes the Loop

> A DTDL twin graph of a press line, kept current from IoT Hub telemetry:
> - The graph decides how urgent a fault is, using the line's capacity and the storeroom's spares,
>   not one press's readings alone.
> - The advice becomes a numbered work order in a maintenance system and a desired property on
>   the press.
> - The press decides whether to follow it, and maintenance closes the loop.

![Architecture](docs/architecture.svg)

Three simulated presses on one line send condition telemetry to IoT Hub every minute.
- **Twin graph:** a Site, its Line, three Presses, a Storeroom, and the Work Orders, modelled in
  DTDL v3 and stored in Cosmos DB. Every write is validated against the models.
- **ingest** (Azure Functions) turns telemetry into each press's condition: a health index from
  vibration and temperature, and a band (healthy, watch, act) with debounce and hysteresis. It
  also records what each press reports back.
- **advise** runs on the Cosmos DB change feed and reconciles the site after every change:
  - **Issue:** when a press leaves the healthy band, it issues an advisory. Priority depends on the
    band, the press's criticality, and whether the line can still run its minimum number of
    presses without it.
  - **Parts:** it reserves a spare kit from the storeroom, or says to order one and how long that
    takes.
  - **Work order:** it files one through a Logic App, the adapter to the maintenance system.
  - **Delivery:** it sends the advisory to the press as a desired property.
- **The press decides.** It accepts an advisory within its local policy, for example running
  derated until the planned stop, or rejects it with a reason. Either way it reports its decision
  back to the twin.
- **Maintenance resolves.** The technician completes the work, healthy telemetry follows, and
  the advisor closes the work order. The kit counts as used and the press runs at full rate again.

## What it demonstrates

| Capability | How |
|------------|-----|
| **DTDL v3 modelling** | Interfaces with properties, telemetry, commands, relationships, enums, objects, maps, arrays and reusable schemas; a validator checks models, twins and relationships ([ADR 0001](docs/adr/0001-twin-graph-on-cosmos-db.md)) |
| **Twin graph** | Twins and relationships in one container partitioned by site; ETag concurrency; the change feed acts as the event route |
| **Graph reasoning** | Line capacity across sibling presses, spare kits reserved or ordered, priority escalation; advisories never relax on their own ([ADR 0003](docs/adr/0003-advisory-rules.md)) |
| **Reliable loop** | Level-triggered reconciliation with idempotent steps: a failed work-order call, a lost delivery or a half-finished close is completed by the next change ([ADR 0002](docs/adr/0002-level-triggered-reconciliation.md)) |
| **Cloud advises, device decides** | Advisory as a desired property, a local policy on the press, acknowledgement in reported properties, maintenance as a direct method ([ADR 0004](docs/adr/0004-cloud-advises-device-decides.md)) |
| **Integration** | Logic App (Consumption) as the work-order adapter: idempotent open, update and close against Table storage |
| **Operations** | `linectl`: register devices, load the graph, show it as a tree, list advisories with timings, list work orders, set stock, record maintenance |

## Security

- **No keys or shared access signatures anywhere:**
  - IoT Hub, Service Bus, Cosmos DB and Log Analytics have local authentication disabled.
  - The storage account has shared keys disabled.
  - Presses authenticate with self-signed X.509 certificates pinned by thumbprint.
- **The Logic App trusts one caller.** Its request trigger has shared access signatures turned off
  and an authorization policy that accepts only a Microsoft Entra ID token issued to the advisor's
  managed identity. The URL the function app holds is not a secret.
- **One identity per job:**
  - The function app runs as a user-assigned managed identity. It reads the queue, writes twins,
    and sets desired properties.
  - The hub writes to the queue with its own identity.
  - The Logic App writes work orders with its own identity, scoped to the one table.
  - The operator gets exactly what `linectl` needs
    ([ADR 0005](docs/adr/0005-identity-and-access.md)).

## Quickstart

**Prerequisites:** Python 3.12+, Azure CLI (`az login`, `az bicep install`), and a subscription
with no existing free IoT hub (Azure allows one per subscription).

```powershell
# 1. Python environment
python -m venv .venv; .venv\Scripts\activate
pip install -r requirements-dev.txt

# 2. Azure: IoT Hub, Service Bus, Cosmos DB, Logic App, function app; loads the twin graph
./infra/deploy.ps1

# 3. Device identities (certificates in certs/, tagged with the site)
python -m service devices add press-01 press-02 press-03

# 4. Run the presses; press-02's bearing is failing (second terminal), press-03 healthy (third)
python -m device press-01 press-02 --degrade press-02:bearing
python -m device press-03

# 5. Watch the graph: watch band and a P3 advisory after about ten minutes, act and P2 later
python -m service graph
python -m service advisories
python -m service workorders

# 6. Restart press-03 with a failing bearing too: the line falls below its minimum (P1), and the
#    only bearing kit is already reserved, so press-03's advisory says to order one
python -m device press-03 --degrade press-03:bearing
python -m service stock bearing-kit 2        # a kit arrives: press-03's advisory is revised

# 7. The technician fixes press-02: healthy telemetry closes the work order
python -m service maintain press-02
python -m service advisories

# 8. A press with a stricter local policy rejects a derate it is asked for
python -m service interval press-01 --ms 10000
python -m device press-01 --degrade press-01:cooling --max-derate 0.1

# 9. Remove everything
./infra/teardown.ps1
```

`linectl` (installed by `pip install -e .`) is the same CLI as `python -m service`. Its exit codes:

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | Operation failed |
| `2` | Invalid input or configuration |

## Verified live

Run end to end on Azure on 2026-11-24 (Central India, free hub).

| Step | Result |
|------|--------|
| Deploy | Cosmos DB serverless, Service Bus, Logic App, Flex Consumption app and hub routing deployed; both functions indexed; the twin graph loaded (6 twins, 5 relationships) |
| Watch band → P3 | press-02's failing bearing reached the watch band. The advisor issued a P3 advisory with the bearing kit reserved, the Logic App filed WO-261124-5B2DA, the press received the advisory as a desired property, and its acceptance came back through the twin-change route |
| Act band → P2 | Revision 2: P2, 24 h window, run at 80%. The press accepted and its production rate dropped to match; the line showed 2 presses available |
| Line capacity | press-03 started to fail while press-02 was in act: a P1 advisory saying "order bearing-kit (lead time 3 d); line below minimum while it is down (1 of 2 presses)" |
| Kit arrives | `linectl stock bearing-kit 2` changed only the storeroom twin; the change feed re-evaluated the site and press-03 received revision 2 ("bearing-kit reserved") within seconds |
| Maintenance | `linectl maintain press-02`, then two healthy readings: resolved 87.6 s after the maintenance; work order closed, kit consumed (stock 2 → 1), advisory removed from the press, full rate restored |
| The press rejects | press-01 with a cooling fault and a 10% local limit: P2, then P1 asking for a 20% derate, which it rejected with its reason recorded in the twin; acknowledgement 1.3 s after the revision (cloud clocks); resolved 16.6 s after maintenance at a 10 s interval |
| Work order access | Trigger URL without a signature; no token: 401; the operator's own Entra ID token: 403 `MisMatchingOAuthClaims`; all 10 calls by the advisor's identity succeeded (3 opens, 4 updates, 3 closes) |
| Usage for the run | 6,856 Cosmos DB request units, 195 function executions, 10 Logic App runs: fractions of a cent |

![First advisory](docs/screenshots/01-first-advisory.png)
![Escalation](docs/screenshots/02-escalation.png)
![Capacity risk](docs/screenshots/03-capacity-risk.png)
![Kit arrives](docs/screenshots/04-kit-arrives.png)
![Maintenance closes the loop](docs/screenshots/05-maintenance-closes-the-loop.png)
![The press rejects](docs/screenshots/06-press-rejects.png)
![Work order access](docs/screenshots/07-work-order-access.png)
![All resolved](docs/screenshots/08-all-resolved.png)

## Tests and CI

```powershell
ruff check . ; ruff format --check . ; pytest
```

The suite covers:
- the DTDL models and validator;
- the twin store with ETag conflicts;
- condition scoring, the advisory engine, and event parsing;
- the whole loop run end to end against in-memory Cosmos DB, work-order and IoT Hub fakes:
  degrade, issue, acknowledge, escalate, a second press putting the line at risk, a kit arriving,
  maintenance, and resolution;
- the retry paths: a failed work-order call, a lost delivery, and a half-finished close that
  must not use a second kit;
- the press simulator's local policy, the CLI, the function app's bindings, the Logic App
  workflow's structure, the Bicep security settings, and the packager.

No Azure is needed to run it. GitHub Actions runs:
- lint, format, and tests on Python 3.12 and 3.13;
- the Bicep build.

## Project layout

```
models/        DTDL v3 interfaces: Site, Line, Press, Storeroom, WorkOrder
twins/         the plant's twin graph definition (plant.json)
twinloop/      shared by the functions and linectl: DTDL validator, twin store, condition,
               engine, reconciler, IoT Hub and work-order adapters
functions/     Azure Functions app: ingest (Service Bus) and advise (Cosmos DB change feed)
device/        press simulator: telemetry, advisories under a local policy, maintenance
service/       linectl: devices, twins, graph, advisories, work orders, stock, maintenance
infra/         Bicep (main, hub routing), the Logic App workflow, deploy and teardown
tests/         unit and end-to-end tests with in-memory fakes
docs/          architecture diagram, ADRs
```

## Cost

**A few cents a day while deployed:**
- The free IoT hub costs nothing. Three presses at one message a minute make 4,320 messages a
  day, about half its quota.
- Cosmos DB serverless, Service Bus Basic, and the Logic App's runs bill per operation; at this
  volume each is cents a day or less.
- The Flex Consumption function app stays within its monthly free grant.
- Storage and Log Analytics cost cents.

Run `infra/teardown.ps1` when finished.

## Design decisions

- [ADR 0001](docs/adr/0001-twin-graph-on-cosmos-db.md): a DTDL twin graph on Cosmos DB
- [ADR 0002](docs/adr/0002-level-triggered-reconciliation.md): level-triggered reconciliation from the change feed
- [ADR 0003](docs/adr/0003-advisory-rules.md): advisory rules from the twin graph
- [ADR 0004](docs/adr/0004-cloud-advises-device-decides.md): the cloud advises, the press decides
- [ADR 0005](docs/adr/0005-identity-and-access.md): identity and access
