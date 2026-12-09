using 'main.bicep'
param profile = 'prod'
param enablePrivateNetworking = true
param enableLocks = true
param logRetentionDays = 90
param tags = { purpose: 'production' }
