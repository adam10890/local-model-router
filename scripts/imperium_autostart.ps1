<#
Imperium background startup on Windows (Task Scheduler task Imperium_Router).

Two different "not running" states:
- off: -Action off or -Action disable disables the task. It stays off across
  reboots until START.bat or -Action on.
- stopped: STOP.bat writes the paused marker. The supervisor exits and does
  not restart the router, but the task stays enabled, so the next sign-in or
  boot (or START.bat) starts Imperium again.
#>
[CmdletBinding()]
param(
    [ValidateSet('install', 'on', 'off', 'status', 'disable', 'run')]
    [string]$Action = 'status',
    [ValidateSet('logon', 'boot')]
    [string]$Mode = 'logon',
    [string]$LocalAppData,
    [string]$RouterRoot
)

$ErrorActionPreference = 'Stop'
$TaskName = 'Imperium_Router'
$ScriptPath = $MyInvocation.MyCommand.Path
$UserLocalAppData = [Environment]::GetFolderPath('LocalApplicationData')
$InstallDir = Join-Path $UserLocalAppData 'Imperium\autostart'
$DeployedScript = Join-Path $InstallDir 'imperium_autostart.ps1'
$RootFile = Join-Path $InstallDir 'router-root.txt'
$PauseFile = Join-Path $InstallDir 'paused'  # STOP.bat writes it; START.bat and a new sign-in clear it
if (-not $RouterRoot -and (Test-Path -LiteralPath $RootFile)) {
    $RouterRoot = (Get-Content -LiteralPath $RootFile -Raw).Trim()
}
if (-not $RouterRoot) { $RouterRoot = Join-Path $PSScriptRoot '..' }
$Root = [IO.Path]::GetFullPath($RouterRoot)

function Get-RouterTask {
    Get-ScheduledTask -TaskPath '\' -TaskName $TaskName -ErrorAction SilentlyContinue
}

function Get-TaskMode($Task) {
    if ($null -eq $Task) { return 'none' }
    if ($Task.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskBootTrigger' }) { return 'boot' }
    if ($Task.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' }) { return 'logon' }
    return 'unknown'
}

function Test-OwnedTask($Task) {
    $Task.Actions.Count -eq 1 -and
        $Task.Actions[0].Arguments.IndexOf($DeployedScript, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
        $Task.Actions[0].Arguments.IndexOf("-RouterRoot `"$Root`"", [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
        $Task.Actions[0].WorkingDirectory -eq $Root
}

function Assert-OwnedTask($Task) {
    if ($null -eq $Task) { return }
    if (-not (Test-OwnedTask $Task)) { throw "Task $TaskName exists but is not owned by this installation." }
}

function Test-RunAllowed {
    $task = Get-RouterTask
    return [bool]($task -and $task.Settings.Enabled -and -not (Test-Path -LiteralPath $PauseFile))
}

function Sync-DeployedScript {
    # The task runs the deployed copy; keep it the same as this checkout's launcher.
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    if ($ScriptPath -ne $DeployedScript) {
        Copy-Item -LiteralPath $ScriptPath -Destination $DeployedScript -Force
    }
}

function Get-Health($BaseUrl, $ExpectedConfig = '') {
    $BaseUrl = $BaseUrl -replace '^http://0\.0\.0\.0:', 'http://127.0.0.1:'
    try {
        $response = Invoke-RestMethod -Uri "$BaseUrl/health" -TimeoutSec 2
        if ($response.service -eq 'lmm-router-observer') {
            if ($ExpectedConfig -and
                (-not $response.config_path -or -not [string]::Equals(
                    [IO.Path]::GetFullPath([string]$response.config_path),
                    [IO.Path]::GetFullPath($ExpectedConfig),
                    [StringComparison]::OrdinalIgnoreCase
                ))) { return 'other_service' }
            return 'ok'
        }
        return 'other_service'
    }
    catch { return 'unavailable' }
}

function Import-EnvFile($Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    foreach ($line in [IO.File]::ReadLines($Path)) {
        $pair = $line.Split('=', 2)
        if ($pair.Count -ne 2 -or $pair[0] -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') { continue }
        if (-not [Environment]::GetEnvironmentVariable($pair[0], 'Process')) {
            [Environment]::SetEnvironmentVariable($pair[0], $pair[1], 'Process')
        }
    }
}

function Get-RunSettings {
    Set-Location -LiteralPath $Root
    if ($LocalAppData) { $env:LOCALAPPDATA = $LocalAppData }
    Import-EnvFile (Join-Path $Root '.env')
    if (-not $env:IMPERIUM_HOME) { $env:IMPERIUM_HOME = Join-Path $env:LOCALAPPDATA 'Imperium' }
    Import-EnvFile (Join-Path $env:IMPERIUM_HOME '.env')
    if (-not $env:A0_LMM_ROUTER_CONFIG) {
        $localConfig = Join-Path $Root 'conf\llama_cpp_servers.yaml'
        if (Test-Path -LiteralPath $localConfig) {
            $env:A0_LMM_ROUTER_CONFIG = $localConfig
        }
        else {
            $env:A0_LMM_ROUTER_CONFIG = Join-Path $env:IMPERIUM_HOME 'conf\llama_cpp_servers.yaml'
        }
    }
    if (-not [IO.Path]::IsPathRooted($env:A0_LMM_ROUTER_CONFIG)) {
        $env:A0_LMM_ROUTER_CONFIG = Join-Path $Root $env:A0_LMM_ROUTER_CONFIG
    }
    if (-not (Test-Path -LiteralPath $env:A0_LMM_ROUTER_CONFIG)) {
        throw 'Imperium config is missing. Run SETUP.bat before enabling background startup.'
    }
    $env:A0_LMM_ROUTER_CONFIG = (Resolve-Path -LiteralPath $env:A0_LMM_ROUTER_CONFIG).Path
    if (-not $env:OBSERVER_HOST) { $env:OBSERVER_HOST = '127.0.0.1' }
    if (-not $env:OBSERVER_PORT) { $env:OBSERVER_PORT = '9000' }
    $baseUrl = "http://$($env:OBSERVER_HOST):$($env:OBSERVER_PORT)"
    if (-not $env:A0_LMM_ROUTER_AGENT_BASE_URL) {
        $env:A0_LMM_ROUTER_AGENT_BASE_URL = "$baseUrl/v1"
    }
    $configDir = Split-Path -Parent $env:A0_LMM_ROUTER_CONFIG
    if ((Test-Path -LiteralPath (Join-Path $configDir 'hermes_gpu_profiles.yaml')) -and
        -not $env:A0_LMM_ROUTER_ENABLE_FLEET_CONTROL) {
        $env:A0_LMM_ROUTER_ENABLE_FLEET_CONTROL = '1'
    }
    $python = Join-Path $Root '.venv\Scripts\python.exe'
    $bundled = Join-Path $Root 'runtime\python\python.exe'
    if (Test-Path -LiteralPath $bundled) { $python = $bundled }
    if (-not (Test-Path -LiteralPath $python)) {
        throw 'Imperium Python runtime is missing. Run SETUP.bat before enabling background startup.'
    }
    return @{ Python = $python; BaseUrl = $baseUrl; ConfigPath = $env:A0_LMM_ROUTER_CONFIG }
}

function Import-StatusEnvironment {
    if ($LocalAppData) { $env:LOCALAPPDATA = $LocalAppData }
    Import-EnvFile (Join-Path $Root '.env')
    if (-not $env:IMPERIUM_HOME) { $env:IMPERIUM_HOME = Join-Path $env:LOCALAPPDATA 'Imperium' }
    Import-EnvFile (Join-Path $env:IMPERIUM_HOME '.env')
}

function Write-Status {
    $task = Get-RouterTask
    if ($task) { Assert-OwnedTask $task }
    $port = if ($env:OBSERVER_PORT) { $env:OBSERVER_PORT } else { '9000' }
    $hostName = if ($env:OBSERVER_HOST) { $env:OBSERVER_HOST } else { '127.0.0.1' }
    $taskInfo = if ($task) { Get-ScheduledTaskInfo -TaskPath '\' -TaskName $TaskName } else { $null }
    [pscustomobject]@{
        installed = [bool]$task
        enabled = [bool]($task -and $task.Settings.Enabled)
        paused = Test-Path -LiteralPath $PauseFile
        mode = Get-TaskMode $task
        boot_trigger_enabled = [bool]($task -and $task.Settings.Enabled -and (Get-TaskMode $task) -eq 'boot')
        task_state = if ($task) { [string]$task.State } else { 'Absent' }
        last_task_result = if ($taskInfo) { $taskInfo.LastTaskResult } else { $null }
        router_health = Get-Health "http://$($hostName):$port"
    } | ConvertTo-Json -Compress
}

if ($Action -eq 'run') {
    # The task only runs at sign-in or boot, or from -Action on: a STOP.bat
    # pause from an earlier session no longer applies.
    Remove-Item -LiteralPath $PauseFile -Force -ErrorAction SilentlyContinue
    $settings = Get-RunSettings
    while (Test-RunAllowed) {
        $health = Get-Health $settings.BaseUrl $settings.ConfigPath
        if ($health -ne 'unavailable') {
            Start-Sleep -Seconds 5
            continue
        }
        & $settings.Python -m local_model_router serve
        if (-not (Test-RunAllowed)) { break }
        Start-Sleep -Seconds 10
    }
    exit 0
}

if ($Action -eq 'status') {
    Import-StatusEnvironment
    Write-Status
    exit 0
}

if ($Action -eq 'install') {
    if (-not (Test-Path -LiteralPath (Join-Path $Root 'START.bat')) -or
        -not (Test-Path -LiteralPath (Join-Path $Root 'STOP.bat'))) {
        throw 'RouterRoot must be a stable Imperium installation directory.'
    }
    Get-RunSettings | Out-Null
    $task = Get-RouterTask
    if ($task) { Assert-OwnedTask $task }
    if ($task -and -not $PSBoundParameters.ContainsKey('Mode')) { $Mode = Get-TaskMode $task }
    if ($Mode -eq 'boot') {
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
        $elevated = ([Security.Principal.WindowsPrincipal]$identity).IsInRole(
            [Security.Principal.WindowsBuiltInRole]::Administrator
        )
        if (-not $elevated) { throw 'Boot mode requires an elevated PowerShell session.' }
    }
    if ($task -and (Get-TaskMode $task) -ne $Mode -and $task.Settings.Enabled) {
        throw 'Turn Imperium off before changing its startup mode.'
    }
    Sync-DeployedScript
    Set-Content -LiteralPath $RootFile -Value $Root -NoNewline
    if (-not $task -or (Get-TaskMode $task) -ne $Mode) {
        $localData = $UserLocalAppData
        $exe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        $args = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$DeployedScript`" -Action run -RouterRoot `"$Root`" -LocalAppData `"$localData`""
        $taskAction = New-ScheduledTaskAction -Execute $exe -Argument $args -WorkingDirectory $Root
        $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        if ($Mode -eq 'boot') {
            $trigger = New-ScheduledTaskTrigger -AtStartup
            $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
        }
        else {
            $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
            $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        }
        $taskSettings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 `
            -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable `
            -AllowStartIfOnBatteries
        $taskSettings.StopIfGoingOnBatteries = $false
        Register-ScheduledTask -TaskPath '\' -TaskName $TaskName -Action $taskAction `
            -Trigger $trigger -Principal $principal -Settings $taskSettings -Force | Out-Null
    }
    $Action = 'on'
}

if ($Action -eq 'on') {
    $task = Get-RouterTask
    if (-not $task -or -not (Test-OwnedTask $task)) {
        # Exit 3: no autostart task for this router root. START.bat then runs the router itself.
        Write-Output 'Autostart is not installed for this router root. Use -Action install first.'
        exit 3
    }
    $settings = Get-RunSettings
    Sync-DeployedScript
    Remove-Item -LiteralPath $PauseFile -Force -ErrorAction SilentlyContinue
    if (-not $task.Settings.Enabled) { Enable-ScheduledTask -TaskPath '\' -TaskName $TaskName | Out-Null }
    $task = Get-RouterTask
    if ($task.State -ne 'Running') { Start-ScheduledTask -TaskPath '\' -TaskName $TaskName }
    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        $task = Get-RouterTask
        if ($task.State -eq 'Running' -and
            (Get-Health $settings.BaseUrl $settings.ConfigPath) -eq 'ok') {
            $ready = $true
            break
        }
        Start-Sleep -Seconds 1
    }
    Write-Status
    if (-not $ready) { throw 'Task started, but Imperium health did not become ready within 30 seconds.' }
    exit 0
}

if ($Action -eq 'off') {
    $task = Get-RouterTask
    if ($task) {
        Assert-OwnedTask $task
        if ($task.Settings.Enabled) { Disable-ScheduledTask -TaskPath '\' -TaskName $TaskName | Out-Null }
    }
    & (Join-Path $Root 'STOP.bat')
    if ($LASTEXITCODE -ne 0) { throw 'Verified Imperium shutdown failed; autostart remains disabled.' }
    Import-StatusEnvironment
    Write-Status
    exit 0
}

if ($Action -eq 'disable') {
    $task = Get-RouterTask
    if ($task) {
        Assert-OwnedTask $task
        if ($task.Settings.Enabled) { Disable-ScheduledTask -TaskPath '\' -TaskName $TaskName | Out-Null }
    }
    exit 0
}
