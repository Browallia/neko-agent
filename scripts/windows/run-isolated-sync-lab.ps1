#Requires -Version 5.1
<#
.SYNOPSIS
    Launch a 100% isolated Neko test instance for visually verifying Desktop -> Close Desktop ->
    Headless CLI Fallback -> CLI Inspection -> Desktop Reload unified-UUID synchronization.
.DESCRIPTION
    NEVER touches your production ~/.myagent data directory or production Neko main session.
    Creates an isolated PERSONAL_AGENT_HOME under %TEMP%\neko-sync-lab-<Port> with:
      - default main_provider = copilot
      - auto_wake_desktop = false  (so closing Desktop cleanly triggers headless CLI fallback
                                    instead of re-launching Desktop immediately)
      - strict_single_session = true
      - bind_host defaults to 127.0.0.1 (pass -BindHost 0.0.0.0 ONLY on your personal host for LAN/phone tests)

    Usage:
      1. Start isolated test lab:
           .\scripts\windows\run-isolated-sync-lab.ps1 -Port 18899
      2. Bind a dedicated test Desktop session UUID:
           .\scripts\windows\run-isolated-sync-lab.ps1 -Port 18899 -BindSessionId "<test-desktop-uuid>"
      3. Inspect live bridge status, lock state, and recent events.jsonl turns:
           .\scripts\windows\run-isolated-sync-lab.ps1 -Port 18899 -Inspect
      4. Remove the isolated test data directory when done:
           .\scripts\windows\run-isolated-sync-lab.ps1 -Port 18899 -Cleanup
#>
[CmdletBinding()]
param(
    [int]$Port = 18899,
    [string]$BindHost = '127.0.0.1',
    [string]$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path,
    [string]$TestHome = '',
    [string]$BindSessionId = '',
    [switch]$Inspect,
    [switch]$Cleanup
)

$ErrorActionPreference = 'Stop'
if (-not $TestHome) {
    $TestHome = Join-Path $env:TEMP "neko-sync-lab-$Port"
}
$baseUrl = "http://127.0.0.1:$Port"
$pythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe'
$bridgeCfgPath = Join-Path $TestHome 'desktop_bridge.json'

function Read-TestToken {
    $tokFile = Join-Path $TestHome 'token'
    if (Test-Path $tokFile) { return (Get-Content -Raw $tokFile).Trim() }
    return ''
}

function Invoke-LabApi([string]$Method, [string]$Path, [hashtable]$Body = $null) {
    $headers = @{ Accept = 'application/json' }
    $tok = Read-TestToken
    if ($tok) { $headers['Authorization'] = "Bearer $tok" }
    $params = @{
        Method          = $Method
        Uri             = "$baseUrl$Path"
        Headers         = $headers
        TimeoutSec      = 10
        UseBasicParsing = $true
    }
    if ($null -ne $Body) {
        $params['ContentType'] = 'application/json; charset=utf-8'
        $params['Body'] = ($Body | ConvertTo-Json -Depth 6)
    }
    return (Invoke-WebRequest @params).Content | ConvertFrom-Json
}

if ($Cleanup) {
    if (Test-Path $TestHome) {
        Remove-Item -Recurse -Force $TestHome
        Write-Host "[OK] Cleaned isolated test home: $TestHome"
    } else {
        Write-Host "[INFO] Isolated test home already absent: $TestHome"
    }
    exit 0
}

if ($BindSessionId) {
    $sid = $BindSessionId.Trim()
    if ($sid -notmatch '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$') {
        throw "BindSessionId must be a valid Copilot session UUID."
    }
    $desktopSessDir = Join-Path $env:USERPROFILE ".copilot\session-state\$sid"
    if (-not (Test-Path (Join-Path $desktopSessDir 'events.jsonl'))) {
        throw "Desktop session directory not found or has no events.jsonl yet: $desktopSessDir. Send 1 initial message in that test Desktop Chat first."
    }
    $res = Invoke-LabApi -Method 'POST' -Path '/api/internal/copilot-bridge/config' -Body @{
        enabled               = $true
        main_session_id       = $sid
        auto_wake_desktop     = $false
        strict_single_session = $true
    }
    Write-Host "[OK] Bound isolated test Neko ($baseUrl) to Desktop test session UUID: $sid"
    $res | ConvertTo-Json -Depth 4
    Write-Host ""
    Write-Host "=== Next Visual Verification Steps ==="
    Write-Host "Step 2: Close Copilot Desktop completely (verify inuse.*.lock disappears with -Inspect)."
    Write-Host "Step 3: Open $baseUrl (or pair from phone on your personal host) and send a test message."
    Write-Host "        Neko will automatically switch to headless `copilot --acp` on UUID $sid."
    Write-Host "Step 4: Inspect in CLI:  copilot --resume $sid"
    Write-Host "Step 5: Reopen Copilot Desktop and open this same test Chat to confirm the CLI turn synced!"
    exit 0
}

if ($Inspect) {
    Write-Host "=== Isolated Test Neko Status ($baseUrl, HOME=$TestHome) ==="
    try {
        $health = Invoke-LabApi -Method 'GET' -Path '/api/health'
        Write-Host "Health: $($health | ConvertTo-Json -Compress)"
        $status = Invoke-LabApi -Method 'GET' -Path '/api/internal/copilot-bridge/status'
        Write-Host "Bridge:"
        $status | ConvertTo-Json -Depth 4
        $sid = $status.main_session_id
    } catch {
        Write-Warning "Isolated test server at $baseUrl is not reachable: $($_.Exception.Message)"
        $sid = ''
        if (Test-Path $bridgeCfgPath) {
            $sid = (Get-Content -Raw $bridgeCfgPath | ConvertFrom-Json).main_session_id
        }
    }
    if ($sid) {
        $desktopSessDir = Join-Path $env:USERPROFILE ".copilot\session-state\$sid"
        $locks = Get-ChildItem -Path $desktopSessDir -Filter 'inuse.*' -ErrorAction SilentlyContinue
        Write-Host "Desktop session dir : $desktopSessDir"
        Write-Host "Active lock files   : $(if ($locks) { ($locks.Name -join ', ') } else { '(none - Desktop closed / unlocked)' })"
        $evFile = Join-Path $desktopSessDir 'events.jsonl'
        if (Test-Path $evFile) {
            Write-Host "=== Recent user/assistant turns in unified events.jsonl ==="
            & $pythonExe -c "import json, pathlib; p = pathlib.Path(r'$evFile'); evs = [json.loads(l) for l in p.read_text(encoding='utf-8').splitlines() if l.strip()]; msgs = [(e['type'], (e.get('data') or {}).get('content','').strip()) for e in evs if e.get('type') in ('user.message','assistant.message') and (e.get('data') or {}).get('content','').strip()]; print(f'Total events={len(evs)}, text turns={len(msgs)}'); [print(f'  [{i+1}] {t}: {c[:100]}') for i,(t,c) in enumerate(msgs[-8:])]"
        }
        Write-Host ""
        Write-Host "CLI inspect command : copilot --resume $sid"
    }
    exit 0
}

if (-not (Test-Path $pythonExe)) {
    throw "Python venv not found at $pythonExe"
}

Write-Host "=== Starting Isolated Neko Sync Test Lab ==="
Write-Host "  Test AGENT_HOME : $TestHome (production ~/.myagent is UNTOUCHED)"
Write-Host "  Listen Address  : http://${BindHost}:${Port}/"
Write-Host "  Mode            : auto_wake_desktop=false, strict_single_session=true"
Write-Host ""
Write-Host "Step 1: In Copilot Desktop, create a dedicated test Chat (e.g. '[Test] Neko Sync Lab') and send 1 hello message."
Write-Host "        Find its UUID (latest folder in `$env:USERPROFILE\.copilot\session-state) and bind it in another terminal:"
Write-Host "          .\scripts\windows\run-isolated-sync-lab.ps1 -Port $Port -BindSessionId '<uuid>'"
Write-Host ""

$env:PERSONAL_AGENT_HOME = $TestHome
$env:PYTHONUTF8 = '1'
$env:HOST = $BindHost
$env:PORT = "$Port"
Set-Location $RepoRoot
& $pythonExe -m backend.ops.server_runner --host $BindHost --port $Port
