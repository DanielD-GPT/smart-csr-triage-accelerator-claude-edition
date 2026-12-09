targetScope = 'resourceGroup'

param name string
param location string = resourceGroup().location
@description('TODO(customer): Existing Logic Apps Workflow Service Plan resource ID.')
param workflowPlanId string
@description('TODO(customer): Key Vault reference to the dedicated runtime storage connection, not raw storage.')
param runtimeStorageSecretUri string
@description('TODO(customer): Pre-created Azure Files content share in the runtime storage account.')
param contentShare string
@description('TODO(customer): UAMI ID already authorized to read the host storage secret.')
param identityId string
@description('TODO(customer): Approved delegated runtime subnet; required for a private deployment.')
param integrationSubnetId string = ''
@description('Non-secret workflow settings, including connection IDs and source mappings.')
param workflowSettings object
param workspaceId string

var privateNetwork = !empty(integrationSubnetId)
var reference = '@Microsoft.KeyVault(SecretUri=${runtimeStorageSecretUri})'
resource app 'Microsoft.Web/sites@2024-04-01' = {
  name: name
  location: location
  kind: 'functionapp,workflowapp'
  identity: {
    type: 'SystemAssigned, UserAssigned'
    userAssignedIdentities: { '${identityId}': {} }
  }
  properties: {
    serverFarmId: workflowPlanId
    virtualNetworkSubnetId: privateNetwork ? integrationSubnetId : null
    publicNetworkAccess: privateNetwork ? 'Disabled' : 'Enabled'
    httpsOnly: true
    keyVaultReferenceIdentity: identityId
    vnetRouteAllEnabled: privateNetwork
    siteConfig: {
      alwaysOn: true
      ftpsState: 'Disabled'
      minTlsVersion: '1.2'
      appSettings: [for pair in items(union(workflowSettings, {
        APP_KIND: 'workflowApp'
        FUNCTIONS_EXTENSION_VERSION: '~4'
        FUNCTIONS_WORKER_RUNTIME: 'dotnet'
        AzureWebJobsStorage: reference
        WEBSITE_CONTENTAZUREFILECONNECTIONSTRING: reference
        WEBSITE_CONTENTSHARE: contentShare
        WEBSITE_CONTENTOVERVNET: privateNetwork ? '1' : '0'
        WEBSITE_SKIP_CONTENTSHARE_VALIDATION: '1'
      })): { name: pair.key, value: string(pair.value) }]
    }
  }
}

resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'workspace'
  scope: app
  properties: {
    workspaceId: workspaceId
    logs: [{ categoryGroup: 'allLogs', enabled: true }]
  }
}
output workflowPrincipalId string = app.identity.principalId
