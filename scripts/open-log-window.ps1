$ErrorActionPreference = 'Stop'
$miniRoot = Split-Path -Parent $PSScriptRoot
$viewer = Join-Path $PSScriptRoot 'log_viewer.py'
$pyw = Join-Path $miniRoot '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $pyw)) {
    $pyw = Join-Path $miniRoot '.venv\Scripts\python.exe'
}
if (-not (Test-Path -LiteralPath $pyw)) {
    throw "Python not found in $miniRoot\.venv\Scripts"
}
if (-not (Test-Path -LiteralPath $viewer)) {
    throw "log_viewer.py not found at $viewer"
}
Start-Process -FilePath $pyw -ArgumentList "`"$viewer`"" | Out-Null
