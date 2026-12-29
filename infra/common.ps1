# Shared by deploy.ps1 (dot-sourced).

$script:Repo = Split-Path $PSScriptRoot -Parent
$script:Python = Join-Path $script:Repo '.venv/Scripts/python.exe'
if (-not (Test-Path $script:Python)) { $script:Python = 'python' }

# az writes warnings to stderr. Windows PowerShell 5.1 turns redirected stderr into error records,
# which 'Stop' would make fatal, so az runs under 'Continue' and its exit code decides success.
function Invoke-AzRaw {
    $ErrorActionPreference = 'Continue'
    & az @args
}

function Invoke-Az {
    $output = Invoke-AzRaw @args
    if ($LASTEXITCODE -ne 0) { throw "az $($args[0..2] -join ' ') failed (exit $LASTEXITCODE)" }
    return $output
}

function Invoke-Linectl {
    $ErrorActionPreference = 'Continue'
    $output = & $script:Python -m service @args
    if ($LASTEXITCODE -ne 0) { throw "linectl $($args[0..1] -join ' ') failed (exit $LASTEXITCODE)" }
    return ($output -join "`n")
}

# New role assignments take a few minutes to apply; retry operations that depend on them.
function Invoke-WithRetry {
    param([scriptblock]$Action, [string]$What, [int]$Attempts = 10, [int]$DelaySeconds = 30)
    for ($attempt = 1; ; $attempt++) {
        try { return & $Action }
        catch {
            if ($attempt -ge $Attempts) { throw }
            Write-Host "$What not ready yet (attempt $attempt): retrying in $DelaySeconds s" -ForegroundColor Yellow
            Start-Sleep -Seconds $DelaySeconds
        }
    }
}
