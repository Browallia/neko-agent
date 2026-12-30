#Requires -Version 5.1
<#
.SYNOPSIS
    Native Windows launcher for Neko Agent (equivalent to start.sh).
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$RunnerArgs
)

$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $Root

$venvScripts = Join-Path $Root '.venv\Scripts'
$toolsBin = Join-Path $Root '.tools\bin'
$extraPaths = @($venvScripts, $toolsBin) | Where-Object { Test-Path $_ }
if ($extraPaths.Count -gt 0) {
    $env:PATH = (($extraPaths -join ';') + ';' + $env:PATH)
}

$venvPython = Join-Path $venvScripts 'python.exe'
$distIndex = Join-Path $Root 'frontend\dist\index.html'

if (Test-Path (Join-Path $Root 'RELEASE_META.json')) {
    if (-not (Test-Path $distIndex) -or -not (Test-Path $venvPython)) {
        [Console]::Error.WriteLine('Incomplete Neko Release: reinstall the archive with scripts\install.ps1.')
        exit 1
    }
    & $venvPython -m backend.ops.server_runner @RunnerArgs
    exit $LASTEXITCODE
}

$releaseMeta = Join-Path $Root 'frontend\dist\.neko-release-meta.json'
$releasePython = Join-Path $Root 'frontend\dist\.neko-venv\Scripts\python.exe'
if ((Test-Path $releaseMeta) -and (Test-Path $releasePython)) {
    & $releasePython -m backend.ops.server_runner @RunnerArgs
    exit $LASTEXITCODE
}

$needsBuild = -not (Test-Path $distIndex)
if (-not $needsBuild) {
    $distTime = (Get-Item $distIndex).LastWriteTimeUtc
    $frontendIndex = Join-Path $Root 'frontend\index.html'
    if ((Test-Path $frontendIndex) -and ((Get-Item $frontendIndex).LastWriteTimeUtc -gt $distTime)) {
        $needsBuild = $true
    } else {
        $srcDir = Join-Path $Root 'frontend\src'
        if (Test-Path $srcDir) {
            $newer = Get-ChildItem -Path $srcDir -File -Recurse |
                Where-Object { $_.LastWriteTimeUtc -gt $distTime } |
                Select-Object -First 1
            if ($null -ne $newer) {
                $needsBuild = $true
            }
        }
    }
}

if ($needsBuild) {
    Push-Location (Join-Path $Root 'frontend')
    try {
        if (-not (Test-Path 'node_modules')) {
            npm ci
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }
        npm run build
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } finally {
        Pop-Location
    }
}

$python = if (Test-Path $venvPython) { $venvPython } else { 'python' }
& $python -m backend.ops.server_runner @RunnerArgs
exit $LASTEXITCODE
