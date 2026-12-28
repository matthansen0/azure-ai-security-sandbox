using none

import { abbrs, sandboxResourceToken, sandboxVnetName } from './main.bicep'
import { containerAppsSubnetName } from './modules/network.bicep'

var subscriptionId = '/subscriptions/${toLower(readEnvironmentVariable('AZURE_SUBSCRIPTION_ID'))}'
var environmentName = readEnvironmentVariable('AZURE_ENV_NAME')
var location = readEnvironmentVariable('AZURE_LOCATION', 'japaneast')
var token = sandboxResourceToken(subscriptionId, environmentName, location)
var group = '${abbrs.resourcesResourceGroups}${environmentName}'

param environment = '${abbrs.appManagedEnvironments}${token}'
param subnet = '${subscriptionId}/resourceGroups/${group}/providers/Microsoft.Network/virtualNetworks/${sandboxVnetName(token)}/subnets/${containerAppsSubnetName}'
