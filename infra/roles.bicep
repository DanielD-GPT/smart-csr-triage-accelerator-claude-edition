param app array
param busName string
param queueName string
param dbName string
param database string
param searchName string
param registryName string
param vaultName string
param storageName string
param insightsName string
param aiName string
param projectName string
param enableClaude bool
resource bus 'Microsoft.ServiceBus/namespaces@2024-01-01' existing = { name: busName }
resource queue 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' existing = { parent: bus, name: queueName }
resource db 'Microsoft.DocumentDB/databaseAccounts@2024-05-15' existing = { name: dbName }
resource search 'Microsoft.Search/searchServices@2024-06-01-preview' existing = { name: searchName }
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = { name: registryName }
resource vault 'Microsoft.KeyVault/vaults@2023-07-01' existing = { name: vaultName }
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = { name: storageName }
resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' existing = {
  parent: storage
  name: 'default'
}
resource archive 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' existing = {
  parent: blobService
  name: 'raw'
}
resource insights 'Microsoft.Insights/components@2020-02-02' existing = { name: insightsName }
resource ai 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = { name: aiName }
resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' existing = { parent: ai, name: projectName }
var worker = app[0].principal
var reviewer = app[1].principal
var sync = app[2].principal
var jobs = app[3].principal
var intake = app[4].principal
var clients = [worker, reviewer, sync, jobs]
var pullClients = concat(clients, [intake])
var rolesPath = 'Microsoft.Authorization/roleDefinitions'
resource busRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (principal, i) in [worker, intake]: {
  name: guid(queue.id, principal, 'bus')
  scope: queue
  properties: {
    roleDefinitionId: subscriptionResourceId(rolesPath, i == 0 ? '4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0' : '69a216fc-b8fb-44d8-bc22-1f3c2cd27a39')
    principalId: principal
    principalType: 'ServicePrincipal'
  }
}]
// Database scope includes the audit and metrics containers in both profiles.
resource cosmosRoles 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-05-15' = [for principal in [worker, reviewer, jobs]: {
  parent: db
  name: guid(db.id, principal, database)
  properties: {
    principalId: principal
    roleDefinitionId: '${db.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002'
    scope: '${db.id}/dbs/${database}'
  }
}]
resource searchRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (principal, i) in [worker, sync]: {
  name: guid(search.id, principal, 'search')
  scope: search
  properties: {
    roleDefinitionId: subscriptionResourceId(rolesPath, i == 0 ? '1407120a-92aa-4202-b7e9-c0e197c71c8f' : '8ebe5a00-799e-43f5-93ac-243d3dce84a7')
    principalId: principal
    principalType: 'ServicePrincipal'
  }
}]
resource pull 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principal in pullClients: {
  name: guid(registry.id, principal, 'pull')
  scope: registry
  properties: {
    roleDefinitionId: subscriptionResourceId(rolesPath, '7f951dda-4ed3-4680-a7ca-43fe172d538d')
    principalId: principal
    principalType: 'ServicePrincipal'
  }
}]
resource secrets 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principal in clients: {
  name: guid(vault.id, principal, 'secrets')
  scope: vault
  properties: {
    roleDefinitionId: subscriptionResourceId(rolesPath, '4633458b-17de-408a-b874-0445c86b69e6')
    principalId: principal
    principalType: 'ServicePrincipal'
  }
}]
resource blobs 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, intake, 'raw-writer')
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId(rolesPath, 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
    principalId: intake
    principalType: 'ServicePrincipal'
  }
}
resource reviewerRawReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(archive.id, reviewer, 'raw-read')
  scope: archive
  properties: {
    roleDefinitionId: subscriptionResourceId(rolesPath, '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1')
    principalId: reviewer
    principalType: 'ServicePrincipal'
  }
}
resource metrics 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principal in pullClients: {
  name: guid(insights.id, principal, 'telemetry')
  scope: insights
  properties: {
    roleDefinitionId: subscriptionResourceId(rolesPath, '3913510d-42f4-4e42-8a64-420c390055eb')
    principalId: principal
    principalType: 'ServicePrincipal'
  }
}]
resource foundry 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principal in [worker, sync]: {
  name: guid(project.id, principal, 'inference')
  scope: project
  properties: {
    roleDefinitionId: subscriptionResourceId(rolesPath, '53ca6127-db72-4b80-b1b0-d745d6d5456d')
    principalId: principal
    principalType: 'ServicePrincipal'
  }
}]
resource claudeInference 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (enableClaude) {
  name: guid(ai.id, worker, 'claude-inference')
  scope: ai
  properties: {
    roleDefinitionId: subscriptionResourceId(rolesPath, 'a97b65f3-24c7-4388-baec-2e87135dc908')
    principalId: worker
    principalType: 'ServicePrincipal'
  }
}
