<#
.SYNOPSIS
    Deploy the twin advisory loop.
.DESCRIPTION
    1. Registers the resource providers it needs.
    2. Deploys main.bicep: IoT Hub (F1) with routing to Service Bus, Cosmos DB (serverless) for the
       twin graph, the Logic App work order adapter, the Flex Consumption function app, storage,
       monitoring, and role assignments.
    3. Publishes the function code (remote build) and waits for the functions to index.
    4. Writes .env for the presses and linectl when it does not exist yet.
    5. Loads the twin graph (twins/plant.json) with linectl.
    Uses the signed-in Azure CLI identity as the operator.
.EXAMPLE
    ./infra/deploy.ps1
#>
[CmdletBinding()]
param(
    [string]$ResourceGroup = 'rg-iot-twins-dev',
    [string]$Location = 'centralindia',
    [string]$SiteId = 'plant-01'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')

foreach ($namespace in 'Microsoft.Devices', 'Microsoft.ServiceBus', 'Microsoft.DocumentDB', 'Microsoft.Storage',
    'Microsoft.Web', 'Microsoft.Logic', 'Microsoft.ManagedIdentity', 'Microsoft.Insights',
    'Microsoft.OperationalInsights') {
    if ((Invoke-AzRaw provider show --namespace $namespace --query registrationState -o tsv) -ne 'Registered') {
        Write-Host "Registering resource provider $namespace"
        Invoke-Az provider register --namespace $namespace --wait | Out-Null
    }
}

$operatorId = Invoke-Az ad signed-in-user show --query id -o tsv
Invoke-Az group create --name $ResourceGroup --location $Location `
    --tags project=azure-iot-twin-advisory environment=dev -o none
Write-Host "Resource group $ResourceGroup ready in $Location"

# A new hub identity can take a minute or two to be usable for its Service Bus role, so the
# routing step may fail on the first attempt; the deployment is idempotent and is retried.
$outputs = $null
for ($attempt = 1; $attempt -le 3 -and -not $outputs; $attempt++) {
    $raw = Invoke-AzRaw deployment group create --resource-group $ResourceGroup `
        --name "twins-$(Get-Date -Format 'yyyyMMddHHmmss')" `
        --template-file (Join-Path $PSScriptRoot 'main.bicep') `
        --parameters "operatorPrincipalId=$operatorId" "siteId=$SiteId" --query properties.outputs -o json
    if ($LASTEXITCODE -eq 0) {
        $outputs = $raw | ConvertFrom-Json
    } elseif ($attempt -lt 3) {
        Write-Host "Infrastructure deployment attempt $attempt failed; retrying in 60 s" -ForegroundColor Yellow
        Start-Sleep -Seconds 60
    }
}
if (-not $outputs) { throw 'Infrastructure deployment failed three times; see the errors above.' }

$app = $outputs.functionAppName.value
$zip = Join-Path ([IO.Path]::GetTempPath()) "twin-functions-$([guid]::NewGuid().ToString('N')).zip"
try {
    & $script:Python (Join-Path $PSScriptRoot 'package.py') $script:Repo $zip
    if ($LASTEXITCODE -ne 0) { throw 'Packaging the function app failed.' }
    Write-Host "Publishing function code to $app (remote build)"
    Invoke-Az functionapp deployment source config-zip --resource-group $ResourceGroup --name $app `
        --src $zip --build-remote true -o none
} finally {
    Remove-Item $zip -ErrorAction SilentlyContinue
}

$deadline = (Get-Date).AddMinutes(10)
$indexed = $false
while (-not $indexed -and (Get-Date) -lt $deadline) {
    $names = Invoke-AzRaw functionapp function list --resource-group $ResourceGroup --name $app --query '[].name' -o tsv
    $indexed = [bool]($names | Where-Object { $_ -like '*/advise' }) -and [bool]($names | Where-Object { $_ -like '*/ingest' })
    if (-not $indexed) { Start-Sleep -Seconds 15 }
}
if (-not $indexed) { throw "Functions did not appear on $app within 10 minutes; check its deployment logs." }
Write-Host 'Functions indexed: ingest, advise'

$values = [ordered]@{
    IOTHUB_HOSTNAME      = $outputs.iotHubHostName.value
    CERTS_DIR            = 'certs'
    COSMOS_ENDPOINT      = $outputs.cosmosEndpoint.value
    STORAGE_ACCOUNT_NAME = $outputs.storageAccountName.value
    SITE_ID              = $SiteId
}
$envFile = Join-Path $script:Repo '.env'
if (Test-Path $envFile) {
    Write-Host "`n.env already exists; check it matches:" -ForegroundColor Yellow
    $values.GetEnumerator() | ForEach-Object { Write-Host "$($_.Key)=$($_.Value)" }
} else {
    $values.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" } | Set-Content -Path $envFile -Encoding ascii
    Write-Host "`nWrote $envFile" -ForegroundColor Green
}

# The operator's Cosmos DB data role can take a few minutes to apply.
Push-Location $script:Repo
try {
    $loaded = Invoke-WithRetry -What 'Cosmos DB data access' -Action { Invoke-Linectl twins load twins/plant.json }
    Write-Host $loaded
} finally {
    Pop-Location
}

Write-Host "`nDeployed hub $($outputs.iotHubName.value), twin graph $($outputs.cosmosEndpoint.value), app $app." -ForegroundColor Green
Write-Host 'Next: linectl devices add press-01 press-02 press-03, then python -m device --all.'
