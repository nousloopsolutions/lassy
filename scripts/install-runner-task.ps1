[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RepoRoot,
    [Parameter(Mandatory = $true)]
    [string]$ControlUrl,
    [Parameter(Mandatory = $true)]
    [string]$RunnerId,
    [Parameter(Mandatory = $true)]
    [string]$WorkspaceConfig,
    [Parameter(Mandatory = $true)]
    [string]$DataDir,
    [string]$TaskName = "LASSY Remote Runner"
)

$ErrorActionPreference = "Stop"
$resolvedRepo = (Resolve-Path -LiteralPath $RepoRoot).Path
$resolvedWorkspaceConfig = (Resolve-Path -LiteralPath $WorkspaceConfig).Path
$resolvedDataDir = (Resolve-Path -LiteralPath $DataDir).Path
$uv = (Get-Command uv -ErrorAction Stop).Source
$venv = Join-Path $resolvedDataDir "venv"
$python = Join-Path $venv "Scripts\python.exe"
$lassy = Join-Path $venv "Scripts\lassy.exe"

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    & $uv venv $venv --python 3.12
    if ($LASTEXITCODE -ne 0) { throw "Failed to create the managed LASSY environment." }
}

$existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -ne $existingTask) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    $deadline = (Get-Date).AddSeconds(15)
    do {
        $ownedProcesses = Get-CimInstance Win32_Process -Filter "Name = 'lassy.exe'" |
            Where-Object { $_.ExecutablePath -eq $lassy }
        if (-not $ownedProcesses) { break }
        Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $deadline)
    if ($ownedProcesses) {
        $ownedProcesses | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    }
}
& $uv pip install --python $python $resolvedRepo
if ($LASTEXITCODE -ne 0) { throw "Failed to install LASSY into its managed environment." }

function Format-ScheduledTaskArgument {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Value
    )

    if ($Value -match '[\r\n\0]') {
        throw "Scheduled task argument cannot contain control characters."
    }

    $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    $escaped = [regex]::Replace($escaped, '(\\+)$', '$1$1')
    return '"' + $escaped + '"'
}

$arguments = @(
    "runner",
    "--control-url", (Format-ScheduledTaskArgument $ControlUrl),
    "--runner-id", (Format-ScheduledTaskArgument $RunnerId),
    "--workspace-config", (Format-ScheduledTaskArgument $resolvedWorkspaceConfig),
    "--data-dir", (Format-ScheduledTaskArgument $resolvedDataDir)
) -join " "

$action = New-ScheduledTaskAction -Execute $lassy -Argument $arguments -WorkingDirectory $resolvedRepo
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -Hidden `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal `
    -UserId $env:USERNAME `
    -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description "Outbound-only signed LASSY job runner" `
    -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State
