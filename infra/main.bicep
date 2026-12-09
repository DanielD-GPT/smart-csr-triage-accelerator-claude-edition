import { Inference } from 'inference.bicep'

targetScope = 'resourceGroup'

@sealed()
type ModelDeployment = {
  deployment: string
  name: string
  version: string
  sku: string
  @minValue(1)
  capacity: int
  format: ('OpenAI' | 'Anthropic')?
}

@sealed()
type ClaudeProviderData = {
  @minLength(1)
  organizationName: string
  @minLength(2)
  @maxLength(2)
  countryCode: string
  industry: 'technology' | 'finance' | 'healthcare' | 'education' | 'retail' | 'manufacturing' | 'government' | 'media' | 'other'
}

@allowed(['dev', 'prod'])
param profile string = 'dev'
@minLength(3)
@maxLength(12)
param prefix string = 'smartcsr'
param location string = resourceGroup().location
param tags object = {}
param enablePrivateNetworking bool = false
param enableLocks bool = profile == 'prod'
@minValue(1)
@maxValue(365)
param rawRetentionDays int = 30
@minValue(30)
@maxValue(365)
param logRetentionDays int = 30
@description('TODO(customer): Approved second Cosmos region; empty keeps zone-only resilience.')
param secondaryRegion string = ''
@description('TODO(customer): Approved and supported secondary region for Log Analytics replication.')
param logReplicaRegion string = ''
@description('TODO(customer): Approved secondary region for Premium ACR replication.')
param registryReplicaRegion string = ''
@description('TODO(customer): Choose models and versions present in your regional catalog before enabling.')
param modelDeployments ModelDeployment[] = []
@description('Worker inference provider and deployment aliases. An empty escalation alias disables escalation.')
param inference Inference?
@description('TODO(customer): Approved organization attestation for Anthropic Marketplace. Supply only with explicit authorization to accept the terms.')
param claudeProviderData ClaudeProviderData?
@description('TODO(customer): Immutable ACR image repository path plus commit tag. Empty deploys foundation only.')
param appImage string = ''
@description('TODO(customer): Entra reviewer app registration, security group, and Easy Auth configuration.')
param reviewerClientId string = ''
param reviewerGroupId string = ''
@description('TODO(customer): Object ID of the read-only Operations Console Entra group.')
param consoleViewerGroupId string = ''
@description('TODO(customer): Object ID of the Operations Console administrator Entra group.')
param consoleAdminGroupId string = ''
@minValue(1)
@maxValue(3650)
param decisionRetentionDays int = 90
@minValue(1)
@maxValue(3650)
param consoleAuditRetentionDays int = 90
@minValue(1)
@maxValue(3650)
param consoleMetricsRetentionDays int = 180
param consoleInputCostPer1k string = '0'
param consoleOutputCostPer1k string = '0'
param reviewerTenantId string = subscription().tenantId
@description('TODO(customer): Single-tenant intake API app registration and Logic Apps caller principal.')
param intakeApiClientId string = ''
param workflowPrincipalId string = ''
@description('TODO(customer): Key Vault URI to the reviewer Easy Auth client secret.')
param reviewerSecretUri string = ''
@description('TODO(customer): ServiceNow HTTPS origin and OAuth application ID; secret value is provisioned separately.')
param serviceNowOrigin string = ''
param serviceNowClientId string = ''
@description('TODO(customer): Operations action group ARM IDs.')
param actionGroupIds array = []

var prod = profile == 'prod'
var privateNetworking = prod || enablePrivateNetworking
var stem = '${prefix}-${profile}-${take(uniqueString(resourceGroup().id), 7)}'
var compact = replace(stem, '-', '')
var database = 'smart-csr'
var queue = 'triage-items'
var roles = ['worker', 'reviewer', 'sync', 'jobs', 'intake']
var resourceTags = union(tags, { environment: profile, application: 'smart-csr' })
var activeInference = inference ?? {
  mode: 'foundry'
  triageDeployment: 'gpt-6-luna'
  escalationDeployment: 'gpt-6.1-sol'
}
var claudeBaseUrl = 'https://${stem}-ai.services.ai.azure.com/anthropic'
var openAiModels = filter(modelDeployments, model => (model.?format ?? 'OpenAI') == 'OpenAI')
var claudeModels = filter(modelDeployments, model => model.?format == 'Anthropic')

resource identities 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = [for name in roles: {
  name: '${stem}-${name}'
  location: location
  tags: resourceTags
}]

resource logs 'Microsoft.OperationalInsights/workspaces@2025-02-01' = {
  name: '${stem}-logs'
  location: location
  tags: union(resourceTags, { csr_workspace_replica: prod && empty(logReplicaRegion) ? 'prod-pending' : 'not-pending' })
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: logRetentionDays
    features: { disableLocalAuth: true }
    publicNetworkAccessForIngestion: privateNetworking ? 'Disabled' : 'Enabled'
    publicNetworkAccessForQuery: privateNetworking ? 'Disabled' : 'Enabled'
    replication: prod && !empty(logReplicaRegion) ? { enabled: true, location: logReplicaRegion } : { enabled: false }
  }
}

resource insights 'Microsoft.Insights/components@2020-02-02' = {
  name: '${stem}-appi'
  location: location
  kind: 'web'
  tags: resourceTags
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logs.id
    DisableLocalAuth: true
    publicNetworkAccessForIngestion: privateNetworking ? 'Disabled' : 'Enabled'
    publicNetworkAccessForQuery: privateNetworking ? 'Disabled' : 'Enabled'
  }
}

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: take('${compact}kv', 24)
  location: location
  tags: resourceTags
  properties: {
    tenantId: subscription().tenantId
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: true
    enableSoftDelete: true
    enablePurgeProtection: true
    softDeleteRetentionInDays: 90
    publicNetworkAccess: privateNetworking ? 'Disabled' : 'Enabled'
    networkAcls: { bypass: 'None', defaultAction: privateNetworking ? 'Deny' : 'Allow' }
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: take('${compact}raw', 24)
  location: location
  kind: 'StorageV2'
  sku: { name: 'Standard_ZRS' }
  tags: resourceTags
  properties: {
    allowSharedKeyAccess: false
    allowBlobPublicAccess: false
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
    defaultToOAuthAuthentication: true
    publicNetworkAccess: privateNetworking ? 'Disabled' : 'Enabled'
    networkAcls: { bypass: 'None', defaultAction: privateNetworking ? 'Deny' : 'Allow' }
  }
}

resource blob 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    deleteRetentionPolicy: { enabled: true, days: 7 }
    containerDeleteRetentionPolicy: { enabled: true, days: 7 }
  }
}

resource raw 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blob
  name: 'raw'
  properties: { publicAccess: 'None' }
}

resource rawRetention 'Microsoft.Storage/storageAccounts/managementPolicies@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    policy: {
      rules: [{
        name: 'expire-raw'
        enabled: true
        type: 'Lifecycle'
        definition: {
          actions: { baseBlob: { delete: { daysAfterModificationGreaterThan: rawRetentionDays } } }
          filters: { blobTypes: ['blockBlob'], prefixMatch: ['raw/'] }
        }
      }]
    }
  }
}

resource bus 'Microsoft.ServiceBus/namespaces@2024-01-01' = {
  name: '${stem}-sb'
  location: location
  tags: resourceTags
  sku: {
    name: prod || privateNetworking ? 'Premium' : 'Standard'
    tier: prod || privateNetworking ? 'Premium' : 'Standard'
    capacity: prod || privateNetworking ? 1 : 0
  }
  properties: {
    disableLocalAuth: true
    minimumTlsVersion: '1.2'
    publicNetworkAccess: privateNetworking ? 'Disabled' : 'Enabled'
    zoneRedundant: prod
  }
}

resource inbox 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: queue
  properties: {
    requiresSession: true
    requiresDuplicateDetection: true
    duplicateDetectionHistoryTimeWindow: 'P1D'
    lockDuration: 'PT1M'
    maxDeliveryCount: 5
    defaultMessageTimeToLive: 'P7D'
    deadLetteringOnMessageExpiration: true
    enablePartitioning: !(prod || privateNetworking)
  }
}

resource busDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'central'
  scope: bus
  properties: {
    workspaceId: logs.id
    // RuntimeAuditLogs is available only on Premium.
    logs: prod || privateNetworking ? [{ category: 'RuntimeAuditLogs', enabled: true }] : [{ category: 'OperationalLogs', enabled: true }]
    metrics: [{ category: 'AllMetrics', enabled: true }]
  }
}

resource vaultDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'central'
  scope: vault
  properties: {
    workspaceId: logs.id
    logs: [{ category: 'AuditEvent', enabled: true }]
    metrics: [{ category: 'AllMetrics', enabled: true }]
  }
}

resource cosmos 'Microsoft.DocumentDB/databaseAccounts@2024-05-15' = {
  name: '${stem}-db'
  location: location
  kind: 'GlobalDocumentDB'
  tags: resourceTags
  properties: {
    databaseAccountOfferType: 'Standard'
    disableLocalAuth: true
    disableKeyBasedMetadataWriteAccess: true
    publicNetworkAccess: privateNetworking ? 'Disabled' : 'Enabled'
    minimalTlsVersion: 'Tls12'
    consistencyPolicy: { defaultConsistencyLevel: 'Session' }
    capabilities: prod ? [] : [{ name: 'EnableServerless' }]
    enableAutomaticFailover: prod && !empty(secondaryRegion)
    backupPolicy: {
      type: 'Continuous'
      continuousModeProperties: { tier: prod ? 'Continuous30Days' : 'Continuous7Days' }
    }
    locations: concat([{
      locationName: location
      failoverPriority: 0
      isZoneRedundant: prod
    }], prod && !empty(secondaryRegion) ? [{
      locationName: secondaryRegion
      failoverPriority: 1
      isZoneRedundant: true
    }] : [])
  }
}

resource db 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2024-05-15' = {
  parent: cosmos
  name: database
  properties: {
    resource: { id: database }
    options: prod ? { autoscaleSettings: { maxThroughput: 4000 } } : {}
  }
}

var containers = [
  { name: 'decisions', path: '/received_date', ttl: decisionRetentionDays * 86400 }
  { name: 'groups', path: '/fingerprint', ttl: -1 }
  { name: 'review_feedback', path: '/received_date', ttl: decisionRetentionDays * 86400 }
  { name: 'reconciliation', path: '/received_date', ttl: decisionRetentionDays * 86400 }
  { name: 'audit', path: '/received_date', ttl: consoleAuditRetentionDays * 86400 }
  { name: 'metrics', path: '/received_date', ttl: consoleMetricsRetentionDays * 86400 }
]

resource collections 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-05-15' = [for item in containers: {
  parent: db
  name: item.name
  properties: {
    resource: {
      id: item.name
      partitionKey: { kind: 'Hash', paths: [item.path] }
      defaultTtl: item.ttl
      indexingPolicy: {
        includedPaths: [{ path: '/*' }]
        excludedPaths: [{ path: '/payload/?' }]
        compositeIndexes: item.name == 'decisions' ? [[
          { path: '/received_at', order: 'ascending' }
          { path: '/id', order: 'ascending' }
        ]] : []
      }
    }
  }
}]

resource search 'Microsoft.Search/searchServices@2025-05-01' = {
  name: '${stem}-search'
  location: location
  tags: resourceTags
  identity: { type: 'SystemAssigned' }
  sku: { name: prod ? 'standard' : 'basic' }
  properties: {
    replicaCount: prod ? 3 : 1
    partitionCount: 1
    disableLocalAuth: true
    publicNetworkAccess: privateNetworking ? 'disabled' : 'enabled'
  }
}

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: 'csracr${compact}'
  location: location
  tags: union(resourceTags, { csr_registry_replica: prod && empty(registryReplicaRegion) ? 'prod-pending' : 'not-pending' })
  sku: { name: privateNetworking ? 'Premium' : 'Basic' }
  properties: {
    adminUserEnabled: false
    publicNetworkAccess: privateNetworking ? 'Disabled' : 'Enabled'
    networkRuleBypassOptions: 'None'
    policies: privateNetworking ? { exportPolicy: { status: 'disabled' } } : null
  }
}

resource registryReplica 'Microsoft.ContainerRegistry/registries/replications@2023-07-01' = if (prod && !empty(registryReplicaRegion)) {
  parent: registry
  name: registryReplicaRegion
  location: registryReplicaRegion
  tags: resourceTags
  properties: { regionEndpointEnabled: true }
}

resource ai 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: '${stem}-ai'
  location: location
  kind: 'AIServices'
  sku: { name: 'S0' }
  tags: resourceTags
  identity: { type: 'SystemAssigned' }
  properties: {
    customSubDomainName: '${stem}-ai'
    allowProjectManagement: true
    disableLocalAuth: true
    publicNetworkAccess: privateNetworking ? 'Disabled' : 'Enabled'
  }
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: ai
  name: 'triage'
  location: location
  identity: { type: 'SystemAssigned' }
  properties: { displayName: 'Smart CSR triage' }
}

@batchSize(1)
resource models 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = [for model in openAiModels: {
  parent: ai
  name: model.deployment
  sku: { name: model.sku, capacity: model.capacity }
  properties: {
    model: { format: 'OpenAI', name: model.name, version: model.version }
    versionUpgradeOption: 'NoAutoUpgrade'
  }
}]

@batchSize(1)
resource anthropicModels 'Microsoft.CognitiveServices/accounts/deployments@2025-10-01-preview' = [for model in claudeModels: {
  parent: ai
  name: model.deployment
  sku: { name: model.sku, capacity: model.capacity }
  properties: {
    model: { format: 'Anthropic', name: model.name, version: model.version }
    // The provider accepts this preview property per Microsoft's Claude starter kit; Bicep's types omit it.
    #disable-next-line BCP037
    modelProviderData: claudeProviderData
    versionUpgradeOption: 'NoAutoUpgrade'
    raiPolicyName: 'Microsoft.DefaultV2'
  }
  dependsOn: [project, models]
}]

var applications = [
  { id: identities[0].id, principal: identities[0].properties.principalId, client: identities[0].properties.clientId }
  { id: identities[1].id, principal: identities[1].properties.principalId, client: identities[1].properties.clientId }
  { id: identities[2].id, principal: identities[2].properties.principalId, client: identities[2].properties.clientId }
  { id: identities[3].id, principal: identities[3].properties.principalId, client: identities[3].properties.clientId }
  { id: identities[4].id, principal: identities[4].properties.principalId, client: identities[4].properties.clientId }
]

module access 'roles.bicep' = {
  name: 'access'
  params: {
    app: applications
    busName: bus.name
    queueName: inbox.name
    dbName: cosmos.name
    database: db.name
    searchName: search.name
    registryName: registry.name
    vaultName: vault.name
    storageName: storage.name
    insightsName: insights.name
    aiName: ai.name
    projectName: project.name
    enableClaude: activeInference.mode == 'claude'
  }
  dependsOn: [raw]
}

module network 'network.bicep' = if (privateNetworking) {
  name: 'network'
  params: {
    stem: stem
    location: location
    tags: resourceTags
    endpoints: [
      { name: 'blob', id: storage.id, group: 'blob', zones: ['privatelink.blob.${environment().suffixes.storage}'] }
      { name: 'bus', id: bus.id, group: 'namespace', zones: ['privatelink.servicebus.windows.net'] }
      { name: 'cosmos', id: cosmos.id, group: 'Sql', zones: ['privatelink.documents.azure.com'] }
      { name: 'search', id: search.id, group: 'searchService', zones: ['privatelink.search.windows.net'] }
      { name: 'registry', id: registry.id, group: 'registry', zones: ['privatelink.azurecr.io'] }
      { name: 'vault', id: vault.id, group: 'vault', zones: ['privatelink.vaultcore.azure.net'] }
      { name: 'foundry', id: ai.id, group: 'account', zones: ['privatelink.cognitiveservices.azure.com', 'privatelink.openai.azure.com', 'privatelink.services.ai.azure.com'] }
    ]
    insightsId: insights.id
    workspaceId: logs.id
  }
}

module apps 'apps.bicep' = {
  name: 'apps'
  params: {
    stem: stem
    location: location
    tags: resourceTags
    prod: prod
    subnet: privateNetworking ? network!.outputs.appsSubnet : ''
    vnetId: privateNetworking ? network!.outputs.vnetId : ''
    workspaceId: logs.id
    app: applications
    appImage: appImage
    registry: registry.properties.loginServer
    busName: bus.name
    queue: queue
    database: database
    cosmosEndpoint: 'https://${cosmos.name}.documents.azure.com:443/'
    searchEndpoint: 'https://${search.name}.search.windows.net'
    foundryEndpoint: 'https://${ai.name}.services.ai.azure.com/api/projects/${project.name}'
    claudeBaseUrl: activeInference.mode == 'claude' ? claudeBaseUrl : ''
    inference: activeInference
    vaultUrl: vault.properties.vaultUri
    reviewerClientId: reviewerClientId
    reviewerGroupId: reviewerGroupId
    consoleViewerGroupId: consoleViewerGroupId
    consoleAdminGroupId: consoleAdminGroupId
    consoleInputCostPer1k: consoleInputCostPer1k
    consoleOutputCostPer1k: consoleOutputCostPer1k
    reviewerTenantId: reviewerTenantId
    reviewerSecretUri: reviewerSecretUri
    intakeApiClientId: intakeApiClientId
    workflowPrincipalId: workflowPrincipalId
    rawEndpoint: storage.properties.primaryEndpoints.blob
    appInsights: insights.properties.ConnectionString
    serviceNowOrigin: serviceNowOrigin
    serviceNowClientId: serviceNowClientId
  }
  dependsOn: [access, models, anthropicModels]
}

module monitor 'monitor.bicep' = {
  name: 'monitor'
  params: {
    stem: stem
    busName: bus.name
    cosmosName: cosmos.name
    searchName: search.name
    storageName: storage.name
    registryName: registry.name
    aiName: ai.name
    insightsName: insights.name
    location: location
    workspaceId: logs.id
    actionGroupIds: actionGroupIds
    tags: resourceTags
  }
}

resource lock 'Microsoft.Authorization/locks@2020-05-01' = if (enableLocks) {
  name: 'retain-csr-resources'
  properties: { level: 'CanNotDelete', notes: 'Remove only after approved backup and teardown.' }
  dependsOn: [apps, monitor, collections]
}

output AZURE_CONTAINER_REGISTRY_ENDPOINT string = registry.properties.loginServer
output AZURE_CONTAINER_REGISTRY_NAME string = registry.name
output AZURE_CONTAINER_APPS_ENVIRONMENT_NAME string = apps.outputs.environment
output FOUNDRY_PROJECT_ENDPOINT string = 'https://${ai.name}.services.ai.azure.com/api/projects/${project.name}'
output CLAUDE_BASE_URL string = activeInference.mode == 'claude' ? claudeBaseUrl : ''
output SEARCH_ENDPOINT string = 'https://${search.name}.search.windows.net'
output KEY_VAULT_URL string = vault.properties.vaultUri
output SERVICEBUS_NAMESPACE string = '${bus.name}.servicebus.windows.net'
output COSMOS_ENDPOINT string = 'https://${cosmos.name}.documents.azure.com:443/'
output INTAKE_URL string = apps.outputs.intakeUrl
output REVIEWER_URL string = apps.outputs.reviewerUrl
output LOG_WORKSPACE_ID string = logs.id
output AZURE_RESOURCE_GROUP string = resourceGroup().name
