// Message routing for the hub, applied after its managed identity holds Azure Service Bus Data
// Sender on the queue. A free hub allows one custom endpoint; both routes share it, and anything
// matching no route falls back to the built-in endpoint. Each message is enriched with the site
// from the device twin's tags, so the advisor knows which twin partition it belongs to.

param hubName string
param location string
param baseProperties object
param serviceBusNamespace string
param queueName string

var endpointName = 'hub-events'

// Kept as plain values: a quoted literal inside the union() expression below fails ARM validation.
var telemetryCondition = '$body.schemaVersion = \'1.0\''
var twinReportedCondition = 'IS_OBJECT($body.properties.reported)'

resource hub 'Microsoft.Devices/IotHubs@2023-06-30' = {
  name: hubName
  location: location
  sku: { name: 'F1', capacity: 1 }
  identity: { type: 'SystemAssigned' }
  properties: union(baseProperties, {
    routing: {
      endpoints: {
        eventHubs: []
        serviceBusQueues: [
          {
            name: endpointName
            authenticationType: 'identityBased'
            endpointUri: 'sb://${serviceBusNamespace}.servicebus.windows.net'
            entityPath: queueName
            subscriptionId: subscription().subscriptionId
            resourceGroup: resourceGroup().name
          }
        ]
        serviceBusTopics: []
        storageContainers: []
      }
      routes: [
        {
          // Telemetry that follows the schema (JSON body, utf-8); anything else falls back.
          name: 'telemetry'
          source: 'DeviceMessages'
          condition: telemetryCondition
          endpointNames: [endpointName]
          isEnabled: true
        }
        {
          // Reported-property changes: advisory acknowledgements and maintenance records.
          name: 'twin-reported'
          source: 'TwinChangeEvents'
          condition: twinReportedCondition
          endpointNames: [endpointName]
          isEnabled: true
        }
      ]
      fallbackRoute: {
        name: '$fallback'
        source: 'DeviceMessages'
        condition: 'true'
        endpointNames: ['events']
        isEnabled: true
      }
      enrichments: [
        { key: 'siteId', value: '$twin.tags.siteId', endpointNames: [endpointName] }
      ]
    }
  })
}
