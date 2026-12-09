targetScope = 'subscription'

param environmentName string
param location string
@allowed(['dev', 'prod'])
param profile string = 'dev'
param resourceGroupName string = 'rg-csr-${environmentName}'
param resourceGroupLocation string = ''
param modelDeploymentsJson string = '[]'
param inferenceJson string = 'null'
param claudeProviderDataJson string = 'null'
param secondaryRegion string = ''
param logReplicaRegion string = ''
param registryReplicaRegion string = ''

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: empty(resourceGroupName) ? 'rg-csr-${environmentName}' : resourceGroupName
  location: empty(resourceGroupLocation) ? location : resourceGroupLocation
  tags: { 'azd-env-name': environmentName, application: 'smart-csr' }
}

module foundation './main.bicep' = {
  name: 'smart-csr-${environmentName}'
  scope: rg
  params: {
    profile: profile
    location: location
    enablePrivateNetworking: profile == 'prod'
    enableLocks: profile == 'prod'
    modelDeployments: json(modelDeploymentsJson)
    inference: json(inferenceJson)
    claudeProviderData: json(claudeProviderDataJson)
    secondaryRegion: secondaryRegion
    logReplicaRegion: logReplicaRegion
    registryReplicaRegion: registryReplicaRegion
    logRetentionDays: profile == 'prod' ? 90 : 30
    tags: { 'azd-env-name': environmentName }
  }
}

output AZURE_RESOURCE_GROUP string = rg.name
output AZURE_CONTAINER_REGISTRY_NAME string = foundation.outputs.AZURE_CONTAINER_REGISTRY_NAME
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = foundation.outputs.AZURE_CONTAINER_REGISTRY_ENDPOINT
output FOUNDRY_PROJECT_ENDPOINT string = foundation.outputs.FOUNDRY_PROJECT_ENDPOINT
output CLAUDE_BASE_URL string = foundation.outputs.CLAUDE_BASE_URL
output SEARCH_ENDPOINT string = foundation.outputs.SEARCH_ENDPOINT
output KEY_VAULT_URL string = foundation.outputs.KEY_VAULT_URL
