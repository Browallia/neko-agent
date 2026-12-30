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

# The Windows venv launcher also needs the base interpreter and its DLLs.
$venvConfig = Get-Content -LiteralPath (Join-Path $repo '.venv\pyvenv.cfg') -Raw
if ($venvConfig -notmatch '(?m)^home\s*=\s*(.+)$') { throw 'Missing Python home in .venv\pyvenv.cfg.' }
$pythonHome = $Matches[1].Trim()
if (-not (Test-Path -LiteralPath (Join-Path $pythonHome 'python.exe') -PathType Leaf)) {
    throw "Invalid base Python home: $pythonHome"
}
New-Item -ItemType Directory -Path $data | Out-Null
foreach ($path in $repo, $folder, $pythonHome) {
    & icacls.exe $path /grant '*S-1-5-19:(OI)(CI)RX' | Out-Null
    if ($LASTEXITCODE) { throw "Cannot grant LocalService read/execute access to '$path' (icacls: $LASTEXITCODE)." }
}
# Discard inherited access without copying it. Keep the service SID and the
# administrators who install WinSW and read its startup logs.
$acl = Get-Acl -LiteralPath $data
$acl.SetAccessRuleProtection($true, $false)
foreach ($sid in 'S-1-5-19', 'S-1-5-18', 'S-1-5-32-544') {
    $identity = [Security.Principal.SecurityIdentifier]::new($sid)
    $rule = [Security.AccessControl.FileSystemAccessRule]::new(
        $identity, 'FullControl', 'ObjectInherit,ContainerInherit', 'None', 'Allow')
    $acl.SetAccessRule($rule)
}
Set-Acl -LiteralPath $data -AclObject $acl
& icacls.exe $data /setowner '*S-1-5-19' | Out-Null
if ($LASTEXITCODE) { throw "Cannot set LocalService as owner of '$data' (icacls: $LASTEXITCODE)." }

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

function Write-Diagnostic([scriptblock]$Probe) {
    # A missing log or failed query must not hide the original error or skip later probes.
    try { & $Probe | Out-Host }
    catch { Write-Warning "Service diagnostic failed: $_" }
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
    $dbAcl = Get-Acl -LiteralPath (Join-Path $data 'agent.sqlite3')
    $dbOwner = $dbAcl.GetOwner([Security.Principal.SecurityIdentifier]).Value
    $dbGrants = $dbAcl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])
    if ($dbOwner -ne 'S-1-5-19' -or ($dbGrants | Where-Object {
        $_.AccessControlType -eq 'Allow' -and $_.IdentityReference.Value -notin @('S-1-5-19', 'S-1-5-18', 'S-1-5-32-544')
    })) { throw 'SQLite ACL is not private to the service account and administrators.' }
    $restart = Invoke-RestMethod "$api/system/restart" -Method Post -NoProxy -TimeoutSec 10
    if ($restart.status -ne 'scheduled') { throw 'Could not schedule a graceful restart.' }
    $new = Wait-Healthy $old
    Stop-Service -Name 'neko-agent' -ErrorAction Stop
    if ((Get-Service 'neko-agent').Status -ne 'Stopped' -or (Get-Process -Id $new -ErrorAction SilentlyContinue)) {
        throw 'Stop-Service did not stop the replacement server.'
    }
} catch {
    for ($e = $_.Exception; $null -ne $e; $e = $e.InnerException) {
        Write-Host "$($e.GetType().FullName): $($e.Message)"
        if ($e.PSObject.Properties['NativeErrorCode']) { Write-Host "NativeErrorCode: $($e.NativeErrorCode)" }
    }
    Write-Diagnostic {
        Get-CimInstance Win32_Service -Filter "Name='neko-agent'" |
            Format-List Name, State, Status, ExitCode, ServiceSpecificExitCode, StartName, PathName
    }
    $logs = Join-Path $data 'logs'
    Write-Diagnostic {
        Get-ChildItem -LiteralPath $logs -File | ForEach-Object {
            Write-Host "--- $($_.FullName) ---"
            Get-Content -LiteralPath $_.FullName -Tail 200 -ErrorAction Continue
        }
    }
    Write-Diagnostic {
        Get-WinEvent -FilterHashtable @{ LogName = 'System', 'Application'; StartTime = (Get-Date).AddMinutes(-3) } |
            Where-Object {
                $_.ProviderName -in 'Service Control Manager', 'neko-agent' -or $_.Message -match 'neko[- ]agent|WinSW'
            } |
            Format-List TimeCreated, LogName, ProviderName, Id, LevelDisplayName, Message
    }
    foreach ($path in $winsw, $config, $data, $logs, $folder, $pythonHome, (Join-Path $repo '.venv\Scripts\python.exe')) {
        Write-Diagnostic { & icacls.exe $path }
    }
    throw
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
