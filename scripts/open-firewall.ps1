[CmdletBinding()]
param(
    [int]$Port = 8765,
    [string]$RuleName = 'MiniCPM-o Voice Gateway (LAN Private)'
)

$ErrorActionPreference = 'Stop'

# Allow inbound TCP only on Private (home LAN) network profile
$existing = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
if ($existing) {
    Write-Host "Firewall rule already exists: $RuleName"
    $existing | Format-Table DisplayName, Enabled, Profile, Action
    exit 0
}

Write-Host "Creating Private-network inbound rule for TCP port $Port ..."
New-NetFirewallRule `
    -DisplayName $RuleName `
    -Direction Inbound `
    -Action Allow `
    -Protocol TCP `
    -LocalPort $Port `
    -Profile Private | Out-Null

Write-Host "Done! Rule '$RuleName' enabled for Private networks only."
