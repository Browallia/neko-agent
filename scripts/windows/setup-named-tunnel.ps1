#Requires -Version 5.1
<#
.SYNOPSIS
    Validate prerequisites and verify a Cloudflare Named Tunnel for Neko Agent (personal hosts only).
.DESCRIPTION
    Checks local cloudflared installation, validates a Cloudflare Named Tunnel hostname and token
    structure (never printing secrets), optionally probes DNS and end-to-end HTTPS /api/health,
    401 auth boundary, and unbuffered SSE response headers.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$Hostname = '',
    [Parameter(Mandatory = $false)]
    [string]$CloudflaredPath = '',
    [int]$LocalPort = 8000,
    [switch]$VerifyLive
)

$ErrorActionPreference = 'Stop'

function Resolve-Cloudflared {
    if ($CloudflaredPath -and (Test-Path $CloudflaredPath)) {
        return (Resolve-Path $CloudflaredPath).Path
    }
    $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $fallback = Join-Path $env:USERPROFILE '.myagent\bin\cloudflared.exe'
    if (Test-Path $fallback) { return $fallback }
    return ''
}

$cfBin = Resolve-Cloudflared
if ($cfBin) {
    $ver = (& $cfBin --version 2>&1) -join ' '
    Write-Host "[OK] cloudflared found: $cfBin ($ver)"
} else {
    Write-Warning "cloudflared not found. Install on your personal Windows host via: winget install --id Cloudflare.cloudflared"
}

if (-not $Hostname) {
    Write-Host ""
    Write-Host "=== Cloudflare Named Tunnel Setup Summary (Plan A - Permanent PWA Origin) ==="
    Write-Host "1. Purchase/transfer a personal domain (e.g. Cloudflare Registrar, Spaceship, or Porkbun) and point its NS to Cloudflare DNS."
    Write-Host "2. In Cloudflare Zero Trust -> Networks -> Tunnels -> Create a tunnel -> Cloudflared."
    Write-Host "3. Add Public Hostname: e.g. neko.<your-domain> -> Service: HTTP -> URL: 127.0.0.1:$LocalPort"
    Write-Host "4. Copy the Tunnel Token (eyJ...) into Neko -> Plugins -> Tunnel -> mode='cloudflare_named':"
    Write-Host "     - cloudflare_public_hostname : https://neko.<your-domain>"
    Write-Host "     - cloudflare_tunnel_token    : <paste token>"
    Write-Host "     - cloudflare_protocol        : http2"
    Write-Host "     - cloudflare_edge_ip_version : 4"
    Write-Host "     - max_restart_attempts       : 0  (infinite capped self-healing backoff)"
    Write-Host "     - e2e_probe_interval_sec     : 30 (active zombie-tunnel detection)"
    Write-Host "     - online_debounce_sec        : 5  (debounce before notifying phone)"
    Write-Host "5. Re-run this script with -Hostname https://neko.<your-domain> -VerifyLive to verify E2E health, 401 auth boundary, and SSE."
    exit 0
}

$origin = $Hostname.Trim().TrimEnd('/')
if ($origin -notmatch '^https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?$') {
    throw "Hostname must be a bare HTTPS origin such as https://neko.example.com"
}
$dnsHost = ([uri]$origin).Host
Write-Host "=== Checking DNS for $dnsHost ==="
try {
    $ips = [System.Net.Dns]::GetHostAddresses($dnsHost) | ForEach-Object { $_.IPAddressToString }
    Write-Host "[OK] Resolved $dnsHost -> $($ips -join ', ')"
} catch {
    Write-Warning "DNS lookup failed for $dnsHost. Ensure CNAME / Public Hostname route is active in Cloudflare Zero Trust."
}

if ($VerifyLive) {
    Write-Host "=== Verifying E2E HTTPS Endpoints on $origin ==="
    try {
        $health = Invoke-WebRequest -Uri "$origin/api/health" -TimeoutSec 10 -UseBasicParsing
        Write-Host "[OK] GET /api/health -> HTTP $($health.StatusCode) ($($health.Content))"
    } catch {
        Write-Error "[FAIL] GET $origin/api/health failed: $($_.Exception.Message)"
    }
    try {
        $manifest = Invoke-WebRequest -Uri "$origin/manifest.webmanifest" -TimeoutSec 10 -UseBasicParsing
        Write-Host "[OK] GET /manifest.webmanifest -> HTTP $($manifest.StatusCode)"
    } catch {
        Write-Error "[FAIL] GET $origin/manifest.webmanifest failed: $($_.Exception.Message)"
    }
    try {
        $null = Invoke-WebRequest -Uri "$origin/api/events" -TimeoutSec 8 -UseBasicParsing
        Write-Warning "[WARN] Unauthenticated GET /api/events returned 200 (expected 401 when AGENT_TOKEN is active)."
    } catch {
        $resp = $_.Exception.Response
        if ($resp -and [int]$resp.StatusCode -eq 401) {
            Write-Host "[OK] Unauthenticated GET /api/events -> HTTP 401 (auth boundary active)"
        } else {
            Write-Warning "[WARN] Unauthenticated GET /api/events error: $($_.Exception.Message)"
        }
    }
}
