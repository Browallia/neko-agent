#Requires -Version 5.1
<#
.SYNOPSIS
    Render WinSW, NSSM, or unattended AtStartup Scheduled Task configuration for Neko Agent on Windows.
.DESCRIPTION
    Supports three unattended process hosts that survive Windows Update / power-loss reboots even
    when no desktop user has logged in:
      - winsw        : Renders a WinSW XML service definition (recommended; automatic crash restarts).
      - nssm         : Renders NSSM CLI registration commands.
      - startup-task : Registers (or prints) a Windows Scheduled Task triggered AtStartup (runs
                       whether user is logged on or not, with automatic restart-on-failure).
#>
[CmdletBinding()]
param(
    [ValidateSet('winsw', 'nssm', 'startup-task')]
    [string]$Manager = 'winsw',
    [string]$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path,
    [string]$AgentHome = (Join-Path $env:USERPROFILE '.myagent'),
    [string]$BindHost = '0.0.0.0',
    [int]$Port = 8000,
    [string]$ServiceUser = "$env:USERDOMAIN\$env:USERNAME",
    [string]$TaskName = 'NekoAgentStartupService',
    [string]$OutputPath = '',
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
$pythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $pythonExe)) {
    throw "Virtual environment Python not found at $pythonExe. Create .venv first."
}

if ($Manager -eq 'winsw') {
    $template = Get-Content -Raw -Path (Join-Path $PSScriptRoot 'neko-agent.winsw.xml')
    $rendered = $template.Replace('%NEKO_REPO%', $RepoRoot).Replace('%NEKO_DATA%', $AgentHome)
    $rendered = $rendered.Replace('--host 0.0.0.0 --port 8000', "--host $BindHost --port $Port")
    if ($ServiceUser) {
        $rendered = $rendered.Replace('.\YourWindowsUsername', $ServiceUser)
    }
    if ($OutputPath) {
        Set-Content -Path $OutputPath -Value $rendered -Encoding UTF8
        Write-Host "Wrote WinSW service config to $OutputPath"
        Write-Host "Next (Administrator PowerShell): winsw install `"$OutputPath`" && winsw start `"$OutputPath`""
    } else {
        Write-Output $rendered
    }
} elseif ($Manager -eq 'nssm') {
    $cmds = @(
        "nssm install neko-agent `"$pythonExe`" -m backend.ops.server_runner --host $BindHost --port $Port",
        "nssm set neko-agent AppDirectory `"$RepoRoot`"",
        "nssm set neko-agent AppEnvironmentExtra `"PERSONAL_AGENT_HOME=$AgentHome`" `"PYTHONUTF8=1`" `"NEKO_RESTART_MODE=supervised`" `"NEKO_NO_BANNER=1`"",
        "nssm set neko-agent AppExit Default Restart",
        "nssm set neko-agent AppRestartDelay 3000",
        "nssm start neko-agent"
    ) -join "`n"
    if ($OutputPath) {
        Set-Content -Path $OutputPath -Value $cmds -Encoding UTF8
        Write-Host "Wrote NSSM setup commands to $OutputPath"
    } else {
        Write-Output $cmds
    }
} else {
    $launcher = Join-Path $AgentHome 'start-neko-startup.ps1'
    $launcherBody = @"
# Auto-generated unattended launcher for Neko Agent (runs without desktop logon)
`$ErrorActionPreference = 'Stop'
`$env:PERSONAL_AGENT_HOME = '$AgentHome'
`$env:PYTHONUTF8 = '1'
`$env:NEKO_RESTART_MODE = 'supervised'
`$env:NEKO_NO_BANNER = '1'
`$binDir = Join-Path '$AgentHome' 'bin'
if (Test-Path `$binDir) { `$env:PATH = "`$binDir;`$env:PATH" }
Set-Location '$RepoRoot'
while (`$true) {
    & '$pythonExe' -m backend.ops.server_runner --host $BindHost --port $Port
    `$code = `$LASTEXITCODE
    if (`$code -ne 0) {
        exit `$code
    }
    # Relaunch after a clean supervised restart when restart_status.json indicates an active handoff.
    `$statusFile = Join-Path '$AgentHome' 'runtime\restart_status.json'
    `$restarting = `$false
    if (Test-Path `$statusFile) {
        try {
            `$st = (Get-Content -Raw -Path `$statusFile | ConvertFrom-Json).status
            if (`$st -in @('stopping', 'verifying', 'restarting', 'scheduled')) { `$restarting = `$true }
        } catch {}
    }
    if (-not `$restarting) {
        exit 0
    }
    Start-Sleep -Seconds 1
}
"@
    if ($Apply) {
        New-Item -ItemType Directory -Force -Path $AgentHome | Out-Null
        Set-Content -Path $launcher -Value $launcherBody -Encoding UTF8
        $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$launcher`"" -WorkingDirectory $RepoRoot
        $trigger = New-ScheduledTaskTrigger -AtStartup
        $settings = New-ScheduledTaskSettingsSet `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries `
            -StartWhenAvailable `
            -RestartCount 999 `
            -RestartInterval (New-TimeSpan -Minutes 1) `
            -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -MultipleInstances IgnoreNew
        $principal = New-ScheduledTaskPrincipal -UserId $ServiceUser -LogonType Password -RunLevel Limited
        Write-Host "Registering unattended AtStartup task '$TaskName' as $ServiceUser (Windows will prompt for account password)..."
        $cred = Get-Credential -UserName $ServiceUser -Message "Enter Windows password for unattended Neko startup task ($TaskName)"
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -User $cred.UserName -Password $cred.GetNetworkCredential().Password -Force | Out-Null
        Write-Host "Registered scheduled task '$TaskName'. It now starts automatically on boot even at the lock screen."
    } else {
        $preview = @(
            "# 1. Launcher script written to: $launcher",
            $launcherBody,
            "",
            "# 2. Run in Administrator PowerShell to register unattended AtStartup task:",
            ".\scripts\windows\install-service.ps1 -Manager startup-task -RepoRoot `"$RepoRoot`" -AgentHome `"$AgentHome`" -BindHost `"$BindHost`" -Port $Port -ServiceUser `"$ServiceUser`" -TaskName `"$TaskName`" -Apply"
        ) -join "`n"
        if ($OutputPath) {
            Set-Content -Path $OutputPath -Value $preview -Encoding UTF8
            Write-Host "Wrote startup-task setup script to $OutputPath"
        } else {
            Write-Output $preview
        }
    }
}
