[CmdletBinding()]
param(
    [ValidateSet('Build', 'Upload', 'Monitor')]
    [string]$Action = 'Build',
    [string]$Port = 'COM5'
)

$ErrorActionPreference = 'Stop'

$miniRoot = Split-Path -Parent $PSScriptRoot
$repoRoot = Split-Path -Parent $miniRoot
$cli = Join-Path $repoRoot '.tools\arduino-cli\arduino-cli.exe'
$config = Join-Path $repoRoot 'arduino-cli.yaml'
$sketchPath = Join-Path $miniRoot 'firmware\c6_minicpm_voice'
$buildPath = Join-Path $miniRoot 'build\c6_minicpm_voice'
$fqbn = 'esp32:esp32:esp32c6:CDCOnBoot=cdc,CPUFreq=160,FlashFreq=80,FlashMode=qio,FlashSize=16M,PartitionScheme=huge_app,UploadSpeed=921600'

if (-not (Test-Path -LiteralPath $cli)) {
    throw "Arduino CLI not found at $cli"
}
New-Item -ItemType Directory -Force -Path $buildPath | Out-Null

switch ($Action) {
    'Build' {
        & $cli compile --config-file $config --fqbn $fqbn --build-path $buildPath --jobs 4 $sketchPath
    }
    'Upload' {
        & $cli compile --config-file $config --fqbn $fqbn --build-path $buildPath --jobs 4 $sketchPath
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        & $cli upload --config-file $config --fqbn $fqbn --port $Port --input-dir $buildPath $sketchPath
    }
    'Monitor' {
        & $cli monitor --config-file $config --port $Port --config baudrate=115200
    }
}
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
