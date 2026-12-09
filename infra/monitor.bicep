param stem string
param busName string
param cosmosName string
param searchName string
param storageName string
param registryName string
param aiName string
param insightsName string
param location string
param workspaceId string
param actionGroupIds array
param tags object
resource bus 'Microsoft.ServiceBus/namespaces@2024-01-01' existing = { name: busName }
resource cosmos 'Microsoft.DocumentDB/databaseAccounts@2024-05-15' existing = { name: cosmosName }
resource search 'Microsoft.Search/searchServices@2024-06-01-preview' existing = { name: searchName }
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = { name: storageName }
resource blob 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' existing = { parent: storage, name: 'default' }
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = { name: registryName }
resource ai 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = { name: aiName }
resource insights 'Microsoft.Insights/components@2020-02-02' existing = { name: insightsName }
var logSettings = { workspaceId: workspaceId, logs: [{ categoryGroup: 'allLogs', enabled: true }] }
var metricSettings = union(logSettings, { metrics: [{ category: 'AllMetrics', enabled: true }] })
resource cosmosDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = { name: 'central', scope: cosmos, properties: metricSettings }
resource searchDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = { name: 'central', scope: search, properties: metricSettings }
resource blobDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = { name: 'central', scope: blob, properties: metricSettings }
resource registryDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = { name: 'central', scope: registry, properties: logSettings }
resource aiDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = { name: 'central', scope: ai, properties: metricSettings }
var events = [
  { name: 'false-suppression', query: 'ContainerAppConsoleLogs | where Log has "triage_false_suppression"', threshold: 0 }
  { name: 'worker-errors', query: 'ContainerAppConsoleLogs | where Log has_any ("triage_retry", "triage_effect_uncertain")', threshold: 0 }
  { name: 'model-errors', query: 'ContainerAppConsoleLogs | where Log has "triage_model_review"', threshold: 4 }
  { name: 'ingestion-gap', query: 'ContainerAppConsoleLogs | where Log has "triage_decision" | summarize count() | where count_ == 0 and dayofweek(now()) between (1d .. 5d) and hourofday(now()) between (13 .. 21)', threshold: 0 }
]
resource alerts 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = [for event in events: {
  name: '${stem}-${event.name}'
  location: location
  tags: tags
  properties: {
    enabled: !empty(actionGroupIds)
    autoMitigate: true
    severity: 2
    scopes: [workspaceId]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT15M'
    skipQueryValidation: true
    criteria: { allOf: [{
      query: event.query
      timeAggregation: 'Count'
      operator: 'GreaterThan'
      threshold: event.threshold
      failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
    }] }
    actions: { actionGroups: actionGroupIds }
  }
}]
resource dlq 'Microsoft.Insights/metricAlerts@2018-03-01' = {
  name: '${stem}-dlq'
  location: 'global'
  tags: tags
  properties: {
    severity: 2
    enabled: !empty(actionGroupIds)
    autoMitigate: true
    scopes: [bus.id]
    evaluationFrequency: 'PT1M'
    windowSize: 'PT5M'
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
      allOf: [{
        name: 'DLQ'
        metricName: 'DeadletteredMessages'
        metricNamespace: 'Microsoft.ServiceBus/namespaces'
        criterionType: 'StaticThresholdCriterion'
        timeAggregation: 'Maximum'
        operator: 'GreaterThan'
        threshold: 0
        dimensions: [{ name: 'EntityName', operator: 'Include', values: ['triage-items'] }]
      }]
    }
    actions: [for group in actionGroupIds: { actionGroupId: group }]
  }
}
resource workbook 'Microsoft.Insights/workbooks@2023-06-01' = {
  name: guid(workspaceId, 'csr-dashboard')
  location: location
  kind: 'shared'
  tags: tags
  properties: {
    displayName: 'Smart CSR operations'
    category: 'workbook'
    sourceId: insights.id
    serializedData: string({
      version: 'Notebook/1.0'
      items: [
        { type: 1, content: { json: '# Smart CSR: activity, errors and reconciliation' }, name: 'header' }
        { type: 3, name: 'activity', content: {
          version: 'KqlItem/1.0'
          query: 'ContainerAppConsoleLogs | where Log has_any ("triage_decision", "triage_false_suppression", "triage_retry", "triage_reconciliation") | summarize Events=count() by bin(TimeGenerated, 15m), ContainerAppName'
          queryType: 0
          resourceType: 'microsoft.operationalinsights/workspaces'
          crossComponentResources: [workspaceId]
          visualization: 'timechart'
        } }
      ]
      fallbackResourceIds: [workspaceId]
    })
  }
}
