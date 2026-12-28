#Requires -Version 5.1
<#
.SYNOPSIS
    Render WinSW or NSSM configuration for running Neko Agent as a headless Windows background service.
#>
[CmdletBinding()]
param(
    [ValidateSet('winsw', 'nssm')]
    [string]$Manager = 'winsw',
    [string]$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path,
    [string]$AgentHome = (Join-Path $env:USERPROFILE '.myagent'),
    [string]$BindHost = '0.0.0.0',
    [int]$Port = 8000,
    [string]$OutputPath = ''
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
    if ($OutputPath) {
        Set-Content -Path $OutputPath -Value $rendered -Encoding UTF8
        Write-Host "Wrote WinSW service config to $OutputPath"
        Write-Host "Next (Administrator PowerShell): winsw install `"$OutputPath`" && winsw start `"$OutputPath`""
    } else {
        Write-Output $rendered
    }
} else {
    $cmds = @(
        "nssm install neko-agent `"$pythonExe`" -m backend.ops.server_runner --host $BindHost --port $Port",
        "nssm set neko-agent AppDirectory `"$RepoRoot`"",
        "nssm set neko-agent AppEnvironmentExtra `"PERSONAL_AGENT_HOME=$AgentHome`" `"NEKO_RESTART_MODE=supervised`" `"NEKO_NO_BANNER=1`"",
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
}
