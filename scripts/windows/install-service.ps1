#Requires -Version 5.1
<#
.SYNOPSIS
    Render WinSW, NSSM, or unattended AtStartup Scheduled Task configuration for Neko Agent on Windows.
.DESCRIPTION
    Supports three unattended process hosts that survive Windows Update / power-loss reboots even
    when no desktop user has logged in:
      - winsw        : Renders a WinSW 3 XML service definition. With -Apply, prompts at install
                       for ordinary accounts. The service account must own AgentHome. Use an
                       elevated WinSW refresh for later changes to SCM settings.
      - nssm         : Previews NSSM registration commands for an explicit non-System -ServiceUser.
      - startup-task : Registers (or prints) a Windows Scheduled Task triggered AtStartup (runs
                       whether user is logged on or not, with automatic restart-on-failure).
#>
[CmdletBinding()]
param(
    [ValidateSet('winsw', 'nssm', 'startup-task')]
    [string]$Manager = 'winsw',
    [string]$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path,
    [string]$AgentHome = (Join-Path $env:USERPROFILE '.myagent'),
    [ValidatePattern('^[a-zA-Z0-9.:-]+$')]
    [string]$BindHost = '0.0.0.0',
    [ValidateRange(1, 65535)]
    [int]$Port = 8000,
    [string]$ServiceUser = '',
    [string]$TaskName = 'NekoAgentStartupService',
    [string]$OutputPath = '',
    [switch]$TaskXml,
    [switch]$Apply,
    [ValidatePattern('^[a-zA-Z0-9._-]{1,64}\z', Options = 'None')]
    [string]$ServiceName = 'neko-agent'
)

$ErrorActionPreference = 'Stop'
$RepoRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($RepoRoot)
$AgentHome = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($AgentHome)
$pythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
    throw "Virtual environment Python not found at $pythonExe. Create .venv first."
}

if ($Manager -in @('winsw', 'nssm')) {
    if ([string]::IsNullOrWhiteSpace($ServiceUser) -or $ServiceUser -match '(^|\\)(LocalSystem|SYSTEM)$' -or
        $ServiceUser -eq 'S-1-5-18') {
        throw 'WinSW and NSSM require -ServiceUser DOMAIN\User (the owner of the data directory), never LocalSystem.'
    }
    $sid = ([Security.Principal.NTAccount]$ServiceUser).Translate([Security.Principal.SecurityIdentifier]).Value
    if ($sid -eq 'S-1-5-18') { throw 'LocalSystem is not a supported service account.' }
}

function Initialize-DataHome([string]$AccountSid) {
    if ($AccountSid -eq [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) {
        Push-Location -LiteralPath $RepoRoot
        try {
            & $pythonExe -c 'from pathlib import Path; import sys; from backend.core.fs_security import ensure_private_data_root; ensure_private_data_root(Path(sys.argv[1]))' $AgentHome
            if ($LASTEXITCODE) { throw 'Cannot use the Windows data directory; see the permissions error above.' }
        } finally {
            Pop-Location
        }
    } elseif (-not (Test-Path -LiteralPath $AgentHome -PathType Container) -or
              -not (Get-Acl -LiteralPath $AgentHome).AreAccessRulesProtected) {
        throw 'Prepare a private data directory owned by the service account before applying this configuration.'
    }
}

if ($Manager -eq 'winsw') {
    $xml = New-Object System.Xml.XmlDocument
    $xml.XmlResolver = $null
    $xml.Load((Join-Path $PSScriptRoot 'neko-agent.winsw.xml'))
    $service = $xml.DocumentElement
    if ($ServiceName -cne 'neko-agent') {
        $service.SelectSingleNode('id').InnerText = $ServiceName
        $service.SelectSingleNode('name').InnerText = "Neko Agent ($ServiceName)"
        $restart = $service.SelectSingleNode("env[@name='NEKO_RESTART_CMD']")
        $restart.SetAttribute('value', $restart.GetAttribute('value').Replace('neko-agent', "'$ServiceName'"))
    }
    $service.SelectSingleNode('executable').InnerText = $pythonExe
    $service.SelectSingleNode('stopexecutable').InnerText = $pythonExe
    $service.SelectSingleNode('startarguments').InnerText = "-m backend.ops.server_runner --host $BindHost --port $Port"
    $service.SelectSingleNode('workingdirectory').InnerText = $RepoRoot
    $service.SelectSingleNode("env[@name='PERSONAL_AGENT_HOME']").SetAttribute('value', $AgentHome)
    $logPath = Join-Path $AgentHome 'logs'
    $service.SelectSingleNode('logpath').InnerText = $logPath
    $service.SelectSingleNode('serviceaccount/username').InnerText = $ServiceUser
    $service.SelectSingleNode('securityDescriptor').InnerText = "D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;CCLCSWRPWPLORC;;;$sid)"
    if ($Apply) {
        if (-not $OutputPath) { throw 'WinSW -Apply requires a persistent -OutputPath.' }
        Initialize-DataHome $sid
        # WinSW opens the wrapper log first as the installer, then as the service account.
        [IO.Directory]::CreateDirectory($logPath) | Out-Null
        # WinSW 3 prompts only when the password element is absent, not empty.
        $account = $service.SelectSingleNode('serviceaccount')
        $account.RemoveChild($account.SelectSingleNode('password')) | Out-Null
    }
    if ($OutputPath) {
        $OutputPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)
        $xml.Save($OutputPath)
        Write-Host "Wrote WinSW service config to $OutputPath"
        if ($Apply) {
            & winsw.exe install $OutputPath --no-elevate
            if ($LASTEXITCODE -ne 0) { throw "WinSW installation failed ($LASTEXITCODE)." }
            Start-Service -Name $service.id -ErrorAction Stop
        } else {
            Write-Host 'Preview only: use -Apply in Administrator PowerShell for WinSW 3 password prompting.'
        }
    } else {
        Write-Output $xml.OuterXml
    }
} elseif ($Manager -eq 'nssm') {
    $cmds = @(
        "# Preview only. Never use LocalSystem. Restrict checkout write access to the service account and Administrators.",
        "nssm install $ServiceName `"$pythonExe`" -m backend.ops.server_runner --host $BindHost --port $Port",
        'if ($LASTEXITCODE) { throw "NSSM installation failed." }',
        "nssm set $ServiceName ObjectName `"$ServiceUser`" `"<REPLACE_WITH_SERVICE_PASSWORD>`"",
        'if ($LASTEXITCODE) { throw "Account setup failed. Remove the incomplete service before reboot." }',
        "nssm set $ServiceName AppDirectory `"$RepoRoot`"",
        "nssm set $ServiceName AppEnvironmentExtra `"PERSONAL_AGENT_HOME=$AgentHome`" `"PYTHONUTF8=1`" `"NEKO_RESTART_MODE=supervised`" `"NEKO_NO_BANNER=1`"",
        "nssm set $ServiceName AppExit Default Restart",
        "nssm set $ServiceName AppRestartDelay 3000",
        "nssm start $ServiceName"
    ) -join "`n"
    if ($OutputPath) {
        Set-Content -LiteralPath $OutputPath -Value $cmds -Encoding UTF8
        Write-Host "Wrote NSSM setup commands to $OutputPath"
    } else {
        Write-Output $cmds
    }
} else {
    if (-not $ServiceUser) { $ServiceUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name }
    $launcher = Join-Path $AgentHome 'start-neko-startup.ps1'
    $homeLiteral = [System.Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($AgentHome)
    $rootLiteral = [System.Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($RepoRoot)
    $pythonLiteral = [System.Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($pythonExe)
    $launcherBody = @"
# Auto-generated unattended launcher for Neko Agent (runs without desktop logon)
`$ErrorActionPreference = 'Stop'
`$env:PERSONAL_AGENT_HOME = '$homeLiteral'
`$env:PYTHONUTF8 = '1'
`$env:NEKO_RESTART_MODE = 'supervised'
`$env:NEKO_NO_BANNER = '1'
`$binDir = Join-Path `$env:PERSONAL_AGENT_HOME 'bin'
if (Test-Path -LiteralPath `$binDir) { `$env:PATH = "`$binDir;`$env:PATH" }
while (`$true) {
    Set-Location -LiteralPath '$rootLiteral'
    & '$pythonLiteral' -m backend.ops.server_runner --host $BindHost --port $Port
    `$code = `$LASTEXITCODE
    if (`$code -ne 0) {
        exit `$code
    }
    # Relaunch after a clean supervised restart when restart_status.json indicates an active handoff.
    `$statusFile = Join-Path `$env:PERSONAL_AGENT_HOME 'runtime\restart_status.json'
    `$restarting = `$false
    if (Test-Path -LiteralPath `$statusFile) {
        try {
            `$st = (Get-Content -Raw -LiteralPath `$statusFile | ConvertFrom-Json).status
            if (`$st -in @('stopping', 'verifying', 'restarting', 'scheduled', 'rolling_back')) { `$restarting = `$true }
        } catch {}
    }
    if (-not `$restarting) {
        exit 0
    }
    Start-Sleep -Seconds 1
}
"@
    if ($Apply -or $TaskXml) {
        $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$launcher`"" -WorkingDirectory $RepoRoot
        $trigger = New-ScheduledTaskTrigger -AtStartup
        $settings = New-ScheduledTaskSettingsSet `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries `
            -StartWhenAvailable `
            -RestartCount 255 `
            -RestartInterval (New-TimeSpan -Minutes 1) `
            -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -MultipleInstances IgnoreNew
        $sid = ([Security.Principal.NTAccount]$ServiceUser).Translate([Security.Principal.SecurityIdentifier]).Value
        if ($sid -eq 'S-1-5-18') { throw 'LocalSystem is not a supported service account.' }
        $logon = if ($sid -in @('S-1-5-19', 'S-1-5-20')) { 'ServiceAccount' } else { 'Password' }
        $principal = New-ScheduledTaskPrincipal -UserId $ServiceUser -LogonType $logon -RunLevel Limited
        $definition = New-ScheduledTask -Action $action -Trigger $trigger -Settings $settings -Principal $principal
        if ($TaskXml) {
            Export-ScheduledTask -InputObject $definition
            return
        }
        $taskSid = ([Security.Principal.NTAccount]$ServiceUser).Translate([Security.Principal.SecurityIdentifier]).Value
        Initialize-DataHome $taskSid
        # The task runs Windows PowerShell 5.1, which needs a BOM for non-ASCII paths.
        [IO.File]::WriteAllText($launcher, $launcherBody, [Text.UTF8Encoding]::new($true))
        if ($logon -eq 'ServiceAccount') {
            Register-ScheduledTask -TaskName $TaskName -InputObject $definition -Force | Out-Null
        } else {
            $cred = Get-Credential -UserName $ServiceUser -Message "Enter Windows password for unattended Neko startup task ($TaskName)"
            Register-ScheduledTask -TaskName $TaskName -InputObject $definition -User $cred.UserName -Password $cred.GetNetworkCredential().Password -Force | Out-Null
        }
        $registered = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        if ($registered.Settings.RestartCount -ne 255 -or $registered.Settings.RestartInterval -ne 'PT1M') {
            throw 'Registered task restart settings did not match the request.'
        }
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
            Set-Content -LiteralPath $OutputPath -Value $preview -Encoding UTF8
            Write-Host "Wrote startup-task setup script to $OutputPath"
        } else {
            Write-Output $preview
        }
    }
}
