[CmdletBinding()]
param(
    [switch]$Mock,
    [ValidateSet('', 'mock', 'minicpm_o', 'pipeline')]
    [string]$Engine = '',
    [string]$BindHost = '0.0.0.0',
    [int]$Port = 8765
)

$ErrorActionPreference = 'Stop'
chcp 65001 > $null
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$miniRoot = Split-Path -Parent $PSScriptRoot
$venvPy = Join-Path $miniRoot '.venv\Scripts\python.exe'
$serverDir = Join-Path $miniRoot 'server'
$cacheRoot = Join-Path $miniRoot 'models\.cache'

if (-not (Test-Path -LiteralPath $venvPy)) {
    throw "Virtual environment missing at $venvPy. Run setup-pc-env.ps1 first."
}

$env:HF_HOME = Join-Path $cacheRoot 'hf'
$env:MODELSCOPE_CACHE = Join-Path $cacheRoot 'modelscope'
if ($Mock) {
    $env:MINICPM_ENGINE = 'mock'
    Write-Host "Starting gateway in MOCK mode (0 VRAM)..."
} elseif ($Engine) {
    $env:MINICPM_ENGINE = $Engine
    Write-Host "Starting gateway with engine=$Engine ..."
} else {
    Remove-Item Env:MINICPM_ENGINE -ErrorAction SilentlyContinue
    Write-Host "Starting LAN voice gateway (config.yaml default)..."
}

Push-Location $serverDir
try {
    & $venvPy -m uvicorn app.main:app --host $BindHost --port $Port --log-level info
} finally {
    Pop-Location
}
