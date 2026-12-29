# ADR 0005: Identity and access

- **Status:** Accepted
- **Date:** 2026-11-24

## Context

Five parties touch the data:
- the presses;
- IoT Hub;
- the advisor (the function app);
- the maintenance-system adapter (the Logic App);
- the operator.

None of them should hold a key, and each should reach only what it uses.

## Decision

- **Local authentication is off everywhere it can be:**
  - IoT Hub, Service Bus, Cosmos DB (including key-based metadata writes) and Log Analytics.
  - Storage has shared keys disabled.
  - Presses use self-signed X.509 certificates pinned by thumbprint, and their keys never leave
    the machine that runs them.
- **The advisor runs as a user-assigned managed identity.** A user-assigned identity exists before
  the function app does, so the Logic App's authorization policy can name it in the same
  deployment.
  - Every trigger connection (host storage, Service Bus, Cosmos DB) is identity-based with that
    client ID.
  - Application Insights ingestion uses Entra ID.
- **The Logic App accepts one caller:**
  - Its request trigger has shared access signatures disabled.
  - An authorization policy requires a token issued by the tenant (`iss`), for Azure Resource
    Manager (`aud`), and to the advisor's identity (`sub`).
  - The function app's `CMMS_URL` is the trigger URL rebuilt without its `sig` parameter, so a
    leaked URL grants nothing.
- **Roles, each scoped as narrowly as the service allows:**

  | Identity | Role | Scope |
  |---|---|---|
  | IoT Hub (system) | Azure Service Bus Data Sender | the `hub-events` queue |
  | Advisor (user-assigned) | Azure Service Bus Data Receiver | the `hub-events` queue |
  | Advisor | Cosmos DB Built-in Data Contributor (data plane) | the account |
  | Advisor | IoT Hub Data Contributor | the hub (desired properties) |
  | Advisor | Storage Blob Data Owner | the storage account (Functions host and deployment package) |
  | Advisor | Monitoring Metrics Publisher | Application Insights |
  | Logic App (system) | Storage Table Data Contributor | the `workorders` table |
  | Operator | IoT Hub Data Contributor | the hub |
  | Operator | Cosmos DB Built-in Data Contributor | the account |
  | Operator | Storage Table Data Reader | the `workorders` table |

## Consequences

- No connection string or key exists to leak, rotate, or store in Key Vault.
- **The Logic App's policy is the gate.** Pinning the subject means another identity in the same
  tenant cannot file work orders, even with a valid token for the same audience.
- **Cosmos DB data roles are a separate system** from Azure RBAC (`sqlRoleAssignments`). Because
  metadata writes with keys are disabled, the containers must be created by the deployment: a
  data-plane identity cannot create them. That is why the `leases` container is in Bicep.
- **Propagation:** new role assignments take a few minutes, and the deploy script retries loading
  the twin graph until the operator's data role applies.
