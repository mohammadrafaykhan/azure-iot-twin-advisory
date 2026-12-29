<#
.SYNOPSIS
    Delete every Azure resource for azure-iot-twin-advisory.
.DESCRIPTION
    Removes the resource group: IoT Hub, Service Bus, Cosmos DB (the twin graph), the Logic App,
    storage (work orders), the function app, its identity, and monitoring. Local device
    certificates and .env are kept.
.EXAMPLE
    ./infra/teardown.ps1 -ResourceGroup rg-iot-twins-dev
#>
[CmdletBinding()]
param(
    [string]$ResourceGroup = 'rg-iot-twins-dev',
    [switch]$Force
)

$ErrorActionPreference = 'Stop'

if ((az group exists --name $ResourceGroup) -ne 'true') {
    Write-Host "Resource group $ResourceGroup does not exist; nothing to delete."
    return
}

if (-not $Force) {
    $answer = Read-Host "Delete resource group '$ResourceGroup' and everything in it? Type the name to confirm"
    if ($answer -ne $ResourceGroup) {
        Write-Host 'Cancelled.'
        return
    }
}

az group delete --name $ResourceGroup --yes
if ($LASTEXITCODE -ne 0) { throw "Failed to delete $ResourceGroup" }
Write-Host "Deleted $ResourceGroup"
