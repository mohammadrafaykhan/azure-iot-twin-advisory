// Twin advisory loop: IoT Hub (F1) routes telemetry and reported-property changes to a Service Bus
// queue with its managed identity; a Flex Consumption function app keeps a DTDL twin graph in
// Cosmos DB (serverless), reconciles advisories from its change feed, files work orders through a
// Logic App, and sends advisories to the presses as desired properties. Every data-plane
// connection uses Microsoft Entra ID; account keys and shared access signatures are disabled.

@description('Azure region for all resources.')
param location string = resourceGroup().location

@description('Object ID of the operator who runs linectl (az ad signed-in-user show --query id -o tsv).')
param operatorPrincipalId string

@description('Site the function app assumes for messages that arrive without a siteId enrichment.')
param siteId string = 'plant-01'

var suffix = uniqueString(resourceGroup().id)
var hubName = 'iot-twins-${suffix}'
var serviceBusName = 'sb-twins-${suffix}'
var queueName = 'hub-events'
var cosmosName = 'cosmos-twins-${suffix}'
var databaseName = 'twins'
var containerName = 'twins'
var storageName = 'sttwins${suffix}'
var workOrderTableName = 'workorders'
var functionAppName = 'func-twins-${suffix}'
var logicAppName = 'logic-cmms-${suffix}'

var roles = {
  serviceBusDataSender: '69a216fc-b8fb-44d8-bc22-1f3c2cd27a39'
  serviceBusDataReceiver: '4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0'
  storageBlobDataOwner: 'b7e6dc6d-f1e8-4753-8033-0f276bb0955b'
  storageTableDataContributor: '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
  storageTableDataReader: '76199698-9eea-4c19-bc75-cec21354c6b6'
  monitoringMetricsPublisher: '3913510d-42f4-4e42-8a64-420c390055eb'
  iotHubDataContributor: '4fc6c259-987e-4a07-842e-c321cc9d413f'
}
// Cosmos DB data-plane role (not Azure RBAC): Cosmos DB Built-in Data Contributor.
var cosmosDataContributor = '00000000-0000-0000-0000-000000000002'

// ---------------------------------------------------------------- observability

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-twins-${suffix}'
  location: location
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
    features: { disableLocalAuth: true }
  }
}

resource insights 'Microsoft.Insights/components@2020-02-02' = {
  name: 'appi-twins-${suffix}'
  location: location
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: workspace.id
    DisableLocalAuth: true
  }
}

// ---------------------------------------------------------------- identity of the advisor

// User-assigned, so the Logic App's authorization policy can name it before the function app exists.
resource advisor 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-advisor-${suffix}'
  location: location
}

// ---------------------------------------------------------------- storage

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageName
  location: location
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource deploymentContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'deployments'
}

resource tableService 'Microsoft.Storage/storageAccounts/tableServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource workOrderTable 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = {
  parent: tableService
  name: workOrderTableName
}

// ---------------------------------------------------------------- service bus

resource serviceBus 'Microsoft.ServiceBus/namespaces@2024-01-01' = {
  name: serviceBusName
  location: location
  sku: { name: 'Basic', tier: 'Basic' }
  properties: {
    disableLocalAuth: true
    minimumTlsVersion: '1.2'
  }
}

resource queue 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: serviceBus
  name: queueName
  properties: {
    lockDuration: 'PT1M'
    maxDeliveryCount: 10
    defaultMessageTimeToLive: 'P1D'
  }
}

// ---------------------------------------------------------------- twin graph

resource cosmos 'Microsoft.DocumentDB/databaseAccounts@2024-11-15' = {
  name: cosmosName
  location: location
  kind: 'GlobalDocumentDB'
  properties: {
    databaseAccountOfferType: 'Standard'
    locations: [
      { locationName: location, failoverPriority: 0, isZoneRedundant: false }
    ]
    capabilities: [{ name: 'EnableServerless' }]
    consistencyPolicy: { defaultConsistencyLevel: 'Session' }
    disableLocalAuth: true
    disableKeyBasedMetadataWriteAccess: true
    minimalTlsVersion: 'Tls12'
    publicNetworkAccess: 'Enabled'
  }
}

resource database 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2024-11-15' = {
  parent: cosmos
  name: databaseName
  properties: {
    resource: { id: databaseName }
  }
}

resource twinContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: containerName
  properties: {
    resource: {
      id: containerName
      partitionKey: { paths: ['/siteId'], kind: 'Hash', version: 2 }
      indexingPolicy: {
        indexingMode: 'consistent'
        automatic: true
        includedPaths: [{ path: '/*' }]
        excludedPaths: [{ path: '/properties/*' }, { path: '/"_etag"/?' }]
      }
    }
  }
}

// Change feed checkpoints for the advise function. Created here because a data-plane identity
// cannot create containers.
resource leaseContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: 'leases'
  properties: {
    resource: {
      id: 'leases'
      partitionKey: { paths: ['/id'], kind: 'Hash', version: 2 }
    }
  }
}

resource cosmosDataRole 'Microsoft.DocumentDB/databaseAccounts/sqlRoleDefinitions@2024-11-15' existing = {
  parent: cosmos
  name: cosmosDataContributor
}

resource advisorCosmos 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-11-15' = {
  parent: cosmos
  name: guid(cosmos.id, advisor.id, cosmosDataContributor)
  properties: {
    roleDefinitionId: cosmosDataRole.id
    principalId: advisor.properties.principalId
    scope: cosmos.id
  }
}

resource operatorCosmos 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-11-15' = {
  parent: cosmos
  name: guid(cosmos.id, operatorPrincipalId, cosmosDataContributor)
  properties: {
    roleDefinitionId: cosmosDataRole.id
    principalId: operatorPrincipalId
    scope: cosmos.id
  }
}

// ---------------------------------------------------------------- IoT hub

var hubProperties = {
  disableLocalAuth: true
  disableDeviceSAS: true
  disableModuleSAS: true
  eventHubEndpoints: {
    events: { retentionTimeInDays: 1, partitionCount: 2 }
  }
  features: 'None'
}

resource hub 'Microsoft.Devices/IotHubs@2023-06-30' = {
  name: hubName
  location: location
  sku: { name: 'F1', capacity: 1 }
  identity: { type: 'SystemAssigned' }
  properties: hubProperties
}

resource hubSendsToQueue 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(queue.id, hub.id, roles.serviceBusDataSender)
  scope: queue
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.serviceBusDataSender)
    principalId: hub.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

// The identity-based endpoint can only be added once the hub's identity holds its role.
module routing 'hub-routing.bicep' = {
  name: 'hub-routing'
  params: {
    hubName: hub.name
    location: location
    baseProperties: hubProperties
    serviceBusNamespace: serviceBus.name
    queueName: queue.name
  }
  dependsOn: [hubSendsToQueue]
}

// ---------------------------------------------------------------- maintenance-system adapter

// Callers need a Microsoft Entra ID token from the advisor's identity; SAS URLs are refused.
resource cmms 'Microsoft.Logic/workflows@2019-05-01' = {
  name: logicAppName
  location: location
  identity: { type: 'SystemAssigned' }
  properties: {
    state: 'Enabled'
    accessControl: {
      triggers: {
        openAuthenticationPolicies: {
          policies: {
            advisor: {
              type: 'AAD'
              claims: [
                { name: 'iss', value: 'https://sts.windows.net/${tenant().tenantId}/' }
                { name: 'aud', value: environment().resourceManager }
                { name: 'sub', value: advisor.properties.principalId }
              ]
            }
          }
        }
        // Documented for Consumption workflows but not yet in the Bicep type definitions.
        #disable-next-line BCP037
        sasAuthenticationPolicy: { state: 'Disabled' }
      }
    }
    definition: loadJsonContent('cmms-workflow.json')
    parameters: {
      tableEndpoint: { value: storage.properties.primaryEndpoints.table }
      tableName: { value: workOrderTableName }
    }
  }
}

resource cmmsTrigger 'Microsoft.Logic/workflows/triggers@2019-05-01' existing = {
  parent: cmms
  name: 'manual'
}

resource cmmsWritesWorkOrders 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(workOrderTable.id, cmms.id, roles.storageTableDataContributor)
  scope: workOrderTable
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.storageTableDataContributor)
    principalId: cmms.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

// ---------------------------------------------------------------- function app

resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: 'plan-twins-${suffix}'
  location: location
  kind: 'functionapp'
  sku: { tier: 'FlexConsumption', name: 'FC1' }
  properties: { reserved: true }
}

resource functionApp 'Microsoft.Web/sites@2024-04-01' = {
  name: functionAppName
  location: location
  kind: 'functionapp,linux'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${advisor.id}': {} }
  }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    siteConfig: {
      minTlsVersion: '1.2'
      ftpsState: 'Disabled'
      appSettings: [
        { name: 'AzureWebJobsStorage__accountName', value: storage.name }
        { name: 'AzureWebJobsStorage__credential', value: 'managedidentity' }
        { name: 'AzureWebJobsStorage__clientId', value: advisor.properties.clientId }
        { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: insights.properties.ConnectionString }
        {
          name: 'APPLICATIONINSIGHTS_AUTHENTICATION_STRING'
          value: 'ClientId=${advisor.properties.clientId};Authorization=AAD'
        }
        { name: 'ServiceBusConnection__fullyQualifiedNamespace', value: '${serviceBus.name}.servicebus.windows.net' }
        { name: 'ServiceBusConnection__credential', value: 'managedidentity' }
        { name: 'ServiceBusConnection__clientId', value: advisor.properties.clientId }
        { name: 'CosmosConnection__accountEndpoint', value: cosmos.properties.documentEndpoint }
        { name: 'CosmosConnection__credential', value: 'managedidentity' }
        { name: 'CosmosConnection__clientId', value: advisor.properties.clientId }
        { name: 'HUB_EVENTS_QUEUE', value: queue.name }
        { name: 'COSMOS_ENDPOINT', value: cosmos.properties.documentEndpoint }
        { name: 'COSMOS_DATABASE', value: databaseName }
        { name: 'COSMOS_CONTAINER', value: containerName }
        { name: 'IOTHUB_HOSTNAME', value: hub.properties.hostName }
        {
          // With shared access signatures disabled the trigger URL carries no sig; callers need an Entra ID token.
          name: 'CMMS_URL'
          value: cmmsTrigger.listCallbackUrl().value
        }
        { name: 'SITE_ID', value: siteId }
        { name: 'AZURE_CLIENT_ID', value: advisor.properties.clientId }
      ]
    }
    functionAppConfig: {
      deployment: {
        storage: {
          type: 'blobContainer'
          value: '${storage.properties.primaryEndpoints.blob}${deploymentContainer.name}'
          authentication: {
            type: 'UserAssignedIdentity'
            userAssignedIdentityResourceId: advisor.id
          }
        }
      }
      scaleAndConcurrency: {
        maximumInstanceCount: 40
        instanceMemoryMB: 512
      }
      runtime: { name: 'python', version: '3.12' }
    }
  }
}

var advisorStorageRoles = [roles.storageBlobDataOwner]

resource advisorStorage 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for role in advisorStorageRoles: {
    name: guid(storage.id, advisor.id, role)
    scope: storage
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', role)
      principalId: advisor.properties.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource advisorReadsQueue 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(queue.id, advisor.id, roles.serviceBusDataReceiver)
  scope: queue
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.serviceBusDataReceiver)
    principalId: advisor.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource advisorWritesTwins 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(hub.id, advisor.id, roles.iotHubDataContributor)
  scope: hub
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.iotHubDataContributor)
    principalId: advisor.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource advisorPublishesTelemetry 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(insights.id, advisor.id, roles.monitoringMetricsPublisher)
  scope: insights
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.monitoringMetricsPublisher)
    principalId: advisor.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// ---------------------------------------------------------------- operator (linectl)

resource operatorHub 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(hub.id, operatorPrincipalId, roles.iotHubDataContributor)
  scope: hub
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.iotHubDataContributor)
    principalId: operatorPrincipalId
    principalType: 'User'
  }
}

resource operatorWorkOrders 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(workOrderTable.id, operatorPrincipalId, roles.storageTableDataReader)
  scope: workOrderTable
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.storageTableDataReader)
    principalId: operatorPrincipalId
    principalType: 'User'
  }
}

output iotHubName string = hub.name
output iotHubHostName string = hub.properties.hostName
output functionAppName string = functionApp.name
output storageAccountName string = storage.name
output cosmosEndpoint string = cosmos.properties.documentEndpoint
output serviceBusNamespace string = serviceBus.name
output logicAppName string = cmms.name
output appInsightsName string = insights.name
