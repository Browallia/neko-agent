#Requires -Version 5.1
<#
.SYNOPSIS
    Decouple Cloudflare Tunnel (cloudflared) from Windows VPN / TUN proxies (e.g. FlClash, Clash Verge).
.DESCRIPTION
    When a system VPN/TUN tool toggles on or off, it injects a low-metric 0.0.0.0/0 virtual route and
    Fake-IP DNS (198.18.0.0/15), breaking active cloudflared connections.
    This helper:
      1. Discovers the active physical IPv4 default gateway (excluding virtual TUN/VPN interfaces).
      2. Installs /24 static routes for Cloudflare Argo Tunnel Edge CIDRs (198.41.192.0/24 and
         198.41.200.0/24) pinned to the physical gateway. Longest-prefix match (/24 > /0) keeps
         cloudflared traffic pinned to the physical NIC across VPN/TUN toggles.
      3. Prints the matching FlClash / Clash Verge YAML bypass snippet (fake-ip-filter, DIRECT rules,
         tun.route-exclude-address).
#>
[CmdletBinding()]
param(
    [switch]$Apply,
    [switch]$Persistent,
    [switch]$Remove,
    [switch]$Status,
    [switch]$PrintFlClashSnippet,
    [string]$GatewayOverride = '',
    [int]$InterfaceIndexOverride = 0
)

$ErrorActionPreference = 'Stop'
$CloudflareEdgeCidrs = @(
    '198.41.192.0/24',
    '198.41.200.0/24'
)
$VirtualAdapterRegex = 'Clash|FlClash|Mihomo|Meta|Wintun|TUN|TAP|Tailscale|WireGuard|ZeroTier|OpenVPN|VPN|vEthernet|Hyper-V|WSL|Loopback|VirtualBox|VMware'

function Get-PhysicalDefaultRoute {
    $routes = Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
        Where-Object { $_.NextHop -and $_.NextHop -ne '0.0.0.0' }
    $candidates = @()
    foreach ($route in $routes) {
        $adapter = Get-NetAdapter -InterfaceIndex $route.InterfaceIndex -ErrorAction SilentlyContinue
        if (-not $adapter) { continue }
        if ($adapter.Status -ne 'Up') { continue }
        $label = "$($adapter.Name) $($adapter.InterfaceDescription)"
        if ($label -match $VirtualAdapterRegex) { continue }
        $candidates += [pscustomobject]@{
            InterfaceIndex = $route.InterfaceIndex
            AdapterName    = $adapter.Name
            Description    = $adapter.InterfaceDescription
            NextHop        = $route.NextHop
            Metric         = $route.RouteMetric + $route.InterfaceMetric
        }
    }
    return $candidates | Sort-Object Metric | Select-Object -First 1
}

function Show-FlClashSnippet {
    $yaml = @'
# --- FlClash / Clash Verge / Mihomo bypass rules for Neko Cloudflare Tunnel ---
dns:
  fake-ip-filter:
    - "+.trycloudflare.com"
    - "+.argotunnel.com"
    - "api.trycloudflare.com"
    - "region1.v2.argotunnel.com"
    - "region2.v2.argotunnel.com"

tun:
  route-exclude-address:
    - "127.0.0.0/8"
    - "198.41.192.0/24"
    - "198.41.200.0/24"

rules:
  # Place these at the TOP of your rules list:
  - PROCESS-NAME,cloudflared.exe,DIRECT
  - DOMAIN-SUFFIX,argotunnel.com,DIRECT
  - DOMAIN-SUFFIX,trycloudflare.com,DIRECT
  - IP-CIDR,198.41.192.0/24,DIRECT,no-resolve
  - IP-CIDR,198.41.200.0/24,DIRECT,no-resolve
'@
    Write-Output $yaml
}

if ($PrintFlClashSnippet) {
    Show-FlClashSnippet
    if (-not ($Apply -or $Remove -or $Status)) { exit 0 }
}

if ($Status -or (-not $Apply -and -not $Remove)) {
    Write-Host "=== Physical Default Gateway ==="
    $phys = Get-PhysicalDefaultRoute
    if ($phys) {
        $phys | Format-Table -AutoSize
    } else {
        Write-Warning "No active physical IPv4 default route detected."
    }
    Write-Host "=== Current Cloudflare Edge Routes ==="
    foreach ($cidr in $CloudflareEdgeCidrs) {
        $existing = Get-NetRoute -AddressFamily IPv4 -DestinationPrefix $cidr -ErrorAction SilentlyContinue
        if ($existing) {
            $existing | Select-Object DestinationPrefix, NextHop, InterfaceIndex, RouteMetric, PolicyStore | Format-Table -AutoSize
        } else {
            Write-Host "  $cidr : (not pinned; follows default route)"
        }
    }
    if (-not $PrintFlClashSnippet) {
        Write-Host "Tip: run with -PrintFlClashSnippet to view FlClash/Mihomo YAML rules, or -Apply (Admin) to pin OS routes."
    }
    exit 0
}

if ($Remove) {
    foreach ($cidr in $CloudflareEdgeCidrs) {
        foreach ($store in @('ActiveStore', 'PersistentStore')) {
            $routes = Get-NetRoute -AddressFamily IPv4 -DestinationPrefix $cidr -PolicyStore $store -ErrorAction SilentlyContinue
            if ($routes) {
                Remove-NetRoute -AddressFamily IPv4 -DestinationPrefix $cidr -PolicyStore $store -Confirm:$false -ErrorAction SilentlyContinue
                Write-Host "Removed $cidr from $store"
            }
        }
    }
    exit 0
}

if ($Apply) {
    if ($GatewayOverride -and $InterfaceIndexOverride -gt 0) {
        $nextHop = $GatewayOverride
        $ifIndex = $InterfaceIndexOverride
        $adapterName = "InterfaceIndex=$ifIndex"
    } else {
        $phys = Get-PhysicalDefaultRoute
        if (-not $phys) {
            throw "Could not detect an active physical IPv4 default gateway. Pass -GatewayOverride and -InterfaceIndexOverride manually."
        }
        $nextHop = $phys.NextHop
        $ifIndex = $phys.InterfaceIndex
        $adapterName = $phys.AdapterName
    }
    $policyStore = if ($Persistent) { 'PersistentStore' } else { 'ActiveStore' }
    Write-Host "Pinning Cloudflare Argo Tunnel Edge CIDRs via $adapterName (ifIndex=$ifIndex, gateway=$nextHop, store=$policyStore)..."
    foreach ($cidr in $CloudflareEdgeCidrs) {
        Remove-NetRoute -AddressFamily IPv4 -DestinationPrefix $cidr -PolicyStore ActiveStore -Confirm:$false -ErrorAction SilentlyContinue
        if ($Persistent) {
            Remove-NetRoute -AddressFamily IPv4 -DestinationPrefix $cidr -PolicyStore PersistentStore -Confirm:$false -ErrorAction SilentlyContinue
        }
        New-NetRoute -DestinationPrefix $cidr -InterfaceIndex $ifIndex -NextHop $nextHop -RouteMetric 5 -PolicyStore $policyStore | Out-Null
        if ($Persistent) {
            New-NetRoute -DestinationPrefix $cidr -InterfaceIndex $ifIndex -NextHop $nextHop -RouteMetric 5 -PolicyStore ActiveStore -ErrorAction SilentlyContinue | Out-Null
        }
        Write-Host "  Pinned $cidr -> $nextHop"
    }
    Write-Host "Done. Also set cloudflare_protocol='http2' and cloudflare_edge_ip_version='4' in neko-plugin-tunnel."
}
