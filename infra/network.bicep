param stem string
param location string
param tags object
param endpoints array
param insightsId string
param workspaceId string
var monitorZones = [
  'privatelink.monitor.azure.com'
  'privatelink.oms.opinsights.azure.com'
  'privatelink.ods.opinsights.azure.com'
  'privatelink.agentsvc.azure-automation.net'
  'privatelink.blob.${environment().suffixes.storage}'
]
var targets = concat(endpoints, [{
  name: 'monitor'
  id: monitor.id
  group: 'azuremonitor'
  zones: monitorZones
}])
var endpointZones = [for endpoint in endpoints: endpoint.zones]
var zoneNames = union(flatten(endpointZones), monitorZones)
resource vnet 'Microsoft.Network/virtualNetworks@2024-01-01' = {
  name: '${stem}-vnet'
  location: location
  tags: tags
  properties: { addressSpace: { addressPrefixes: ['10.96.0.0/16'] } }
}
var subnetNames = ['apps', 'private-endpoints']
resource nsgs 'Microsoft.Network/networkSecurityGroups@2024-01-01' = [for name in subnetNames: {
  name: '${stem}-${name}-nsg'
  location: location
  tags: tags
  properties: {
    securityRules: [{
      name: 'deny-lateral-admin'
      properties: {
        priority: 100
        protocol: 'Tcp'
        access: 'Deny'
        direction: 'Outbound'
        sourceAddressPrefix: '*'
        sourcePortRange: '*'
        destinationAddressPrefix: 'VirtualNetwork'
        destinationPortRanges: ['22', '3389']
      }
    }]
  }
}]
resource egressIp 'Microsoft.Network/publicIPAddresses@2024-01-01' = {
  name: '${stem}-egress'
  location: location
  tags: tags
  sku: { name: 'Standard' }
  zones: ['1', '2', '3']
  properties: { publicIPAllocationMethod: 'Static' }
}
resource egress 'Microsoft.Network/natGateways@2024-01-01' = {
  name: '${stem}-egress'
  location: location
  tags: tags
  sku: { name: 'Standard' }
  properties: { publicIpAddresses: [{ id: egressIp.id }] }
}
resource apps 'Microsoft.Network/virtualNetworks/subnets@2024-05-01' = {
  parent: vnet
  name: 'apps'
  properties: {
    addressPrefix: '10.96.0.0/23'
    defaultOutboundAccess: false
    networkSecurityGroup: { id: nsgs[0].id }
    natGateway: { id: egress.id }
    delegations: [{ name: 'aca', properties: { serviceName: 'Microsoft.App/environments' } }]
  }
}
resource pe 'Microsoft.Network/virtualNetworks/subnets@2024-05-01' = {
  parent: vnet
  name: 'private-endpoints'
  properties: {
    addressPrefix: '10.96.2.0/24'
    defaultOutboundAccess: false
    networkSecurityGroup: { id: nsgs[1].id }
    privateEndpointNetworkPolicies: 'NetworkSecurityGroupEnabled'
  }
}
resource monitor 'Microsoft.Insights/privateLinkScopes@2021-07-01-preview' = {
  name: '${stem}-ampls'
  location: 'global'
  tags: tags
  properties: { accessModeSettings: { ingestionAccessMode: 'PrivateOnly', queryAccessMode: 'PrivateOnly' } }
}
resource links 'Microsoft.Insights/privateLinkScopes/scopedResources@2021-07-01-preview' = [for (id, i) in [insightsId, workspaceId]: {
  parent: monitor
  name: 'monitor-${i}'
  properties: { linkedResourceId: id }
}]
resource dns 'Microsoft.Network/privateDnsZones@2020-06-01' = [for zone in zoneNames: {
  name: zone
  location: 'global'
  tags: tags
}]
resource dnsLinks 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2020-06-01' = [for (zone, i) in zoneNames: {
  parent: dns[i]
  name: '${stem}-link'
  location: 'global'
  properties: { virtualNetwork: { id: vnet.id }, registrationEnabled: false }
}]
resource privateEndpoints 'Microsoft.Network/privateEndpoints@2024-01-01' = [for endpoint in targets: {
  name: '${stem}-${endpoint.name}-pe'
  location: location
  tags: tags
  properties: {
    subnet: { id: pe.id }
    privateLinkServiceConnections: [{
      name: endpoint.name
      properties: { privateLinkServiceId: endpoint.id, groupIds: [endpoint.group] }
    }]
  }
  dependsOn: [links]
}]
resource zoneGroups 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-01-01' = [for (endpoint, i) in targets: {
  parent: privateEndpoints[i]
  name: 'default'
  properties: {
    privateDnsZoneConfigs: map(endpoint.zones, zone => {
      name: replace(zone, '.', '-')
      properties: { privateDnsZoneId: resourceId('Microsoft.Network/privateDnsZones', zone) }
    })
  }
  dependsOn: [dnsLinks]
}]
output appsSubnet string = apps.id
output vnetId string = vnet.id
