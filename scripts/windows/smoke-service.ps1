#Requires -RunAsAdministrator
# Native integration gate for disposable Windows runners only.
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted') {
    throw 'This smoke test requires a disposable GitHub-hosted Windows runner.'
}
if (Get-Service -Name 'neko-agent' -ErrorAction SilentlyContinue) {
    throw 'Refusing to modify an existing service.'
}

$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$installer = Join-Path $PSScriptRoot 'install-service.ps1'
$id = [guid]::NewGuid().ToString('N')
$folder = Join-Path $repo ".pytest_cache\scm-$id"
$taskName = "NekoAgentSmoke-$id"
$data = Join-Path $folder 'data & logs'
$config = Join-Path $folder 'service.xml'
$winsw = Join-Path $folder 'winsw.exe'
$user = 'NT AUTHORITY\LocalService'
New-Item -ItemType Directory -Path $data | Out-Null
& icacls.exe $repo /grant '*S-1-5-19:(OI)(CI)RX' | Out-Null
if ($LASTEXITCODE) { throw 'Cannot grant the test service read access.' }
& icacls.exe $data /grant '*S-1-5-19:(OI)(CI)M' | Out-Null
if ($LASTEXITCODE) { throw 'Cannot prepare the test service data directory.' }

Invoke-WebRequest 'https://github.com/winsw/winsw/releases/download/v3.0.0-alpha.11/WinSW-net461.exe' -OutFile $winsw
if ((Get-FileHash $winsw -Algorithm SHA256).Hash -ne '91BCE26B4FA3A7534E7967C1804D7417737B7169014435E5B3B31924BF19F3EE') {
    throw 'Unexpected WinSW release checksum.'
}
$env:PATH = "$folder;$env:PATH"
$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
$listener.Start()
$port = $listener.LocalEndpoint.Port
$listener.Stop()
$api = "http://127.0.0.1:$port/api"
$options = @{ RepoRoot = $repo; AgentHome = $data; ServiceUser = $user; BindHost = '127.0.0.1'; Port = $port }

function Wait-Healthy([int]$OldPid = 0) {
    $deadline = [datetime]::UtcNow.AddSeconds(75)
    do {
        Start-Sleep -Milliseconds 400
        try {
            $health = Invoke-RestMethod "$api/health" -NoProxy -TimeoutSec 3
            if ($health.status -ne 'ok' -or -not $health.pid -or $health.pid -eq $OldPid) { continue }
            if ($OldPid -and (Invoke-RestMethod "$api/version" -NoProxy -TimeoutSec 3).restart_phase -ne 'VERIFIED') {
                continue
            }
        } catch { continue }
        $wrapper = Get-CimInstance Win32_Service -Filter "Name='neko-agent'"
        if ($wrapper.State -ne 'Running' -or
            ([Security.Principal.NTAccount]$wrapper.StartName).Translate([Security.Principal.SecurityIdentifier]).Value -ne 'S-1-5-19') {
            throw 'Wrong service state or account.'
        }
        $ancestor = $health.pid
        for ($i = 0; $i -lt 8 -and $ancestor; $i++) {
            if ($ancestor -eq $wrapper.ProcessId) { return $health.pid }
            $ancestor = (Get-CimInstance Win32_Process -Filter "ProcessId=$ancestor").ParentProcessId
        }
        throw 'The responding server is not owned by WinSW.'
    } while ([datetime]::UtcNow -lt $deadline)
    throw 'Service health or verified replacement timed out.'
}

try {
    foreach ($attempt in 1..2) {
        & $installer -Manager startup-task @options -TaskName $taskName -Apply
        [xml]$task = Export-ScheduledTask -TaskName $taskName
        $bootNode = $task.SelectSingleNode('//*[local-name()="BootTrigger"]')
        $restartNode = $task.SelectSingleNode('//*[local-name()="RestartOnFailure"]/*[local-name()="Count"]')
        $restartCount = if ($restartNode) { $restartNode.InnerText } else { '' }
        if ($null -eq $bootNode -or $restartCount -ne '255') {
            throw "Task registration $attempt failed validation (BootTrigger=$($null -ne $bootNode), RestartCount='$restartCount')."
        }
    }
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    & $installer -Manager winsw @options -OutputPath $config -Apply
    $old = Wait-Healthy
    $restart = Invoke-RestMethod "$api/system/restart" -Method Post -NoProxy -TimeoutSec 10
    if ($restart.status -ne 'scheduled') { throw 'Could not schedule a graceful restart.' }
    $new = Wait-Healthy $old
    Stop-Service -Name 'neko-agent' -ErrorAction Stop
    if ((Get-Service 'neko-agent').Status -ne 'Stopped' -or (Get-Process -Id $new -ErrorAction SilentlyContinue)) {
        throw 'Stop-Service did not stop the replacement server.'
    }
} finally {
    if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    }
    $owned = Get-CimInstance Win32_Service -Filter "Name='neko-agent'"
    if ($owned -and $owned.PathName.Contains($winsw)) {
        Stop-Service 'neko-agent' -ErrorAction SilentlyContinue
        & $winsw uninstall $config --no-elevate
        if ($LASTEXITCODE) { throw 'WinSW cleanup failed.' }
    }
}
