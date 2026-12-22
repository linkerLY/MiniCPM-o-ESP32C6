[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$miniRoot = Split-Path -Parent $PSScriptRoot
$venvDir = Join-Path $miniRoot '.venv'
$cacheDir = Join-Path $miniRoot 'models\.cache'
$pipCache = Join-Path $cacheDir 'pip'

New-Item -ItemType Directory -Force -Path $cacheDir, $pipCache | Out-Null
$env:PIP_CACHE_DIR = $pipCache
$env:TMP = Join-Path $cacheDir 'tmp'
$env:TEMP = $env:TMP
New-Item -ItemType Directory -Force -Path $env:TMP | Out-Null

# Direct connection (no proxy) is faster and avoids proxy stalls for both PyTorch & Tsinghua PyPI
Remove-Item Env:HTTP_PROXY, Env:HTTPS_PROXY, Env:ALL_PROXY, Env:http_proxy, Env:https_proxy, Env:all_proxy -ErrorAction SilentlyContinue

$pyCmd = (Get-Command python -ErrorAction Stop).Source
Write-Host "Using Python: $pyCmd"
& $pyCmd --version

if (-not (Test-Path -LiteralPath (Join-Path $venvDir 'Scripts\python.exe'))) {
    Write-Host "Creating venv at $venvDir ..."
    & $pyCmd -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create venv" }
}

$venvPy = Join-Path $venvDir 'Scripts\python.exe'
$venvPip = Join-Path $venvDir 'Scripts\pip.exe'

Write-Host "Upgrading pip, setuptools, wheel (Tsinghua mirror, direct) ..."
& $venvPy -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --upgrade pip setuptools wheel
if ($LASTEXITCODE -ne 0) { throw "Failed to upgrade pip" }

Write-Host "Installing PyTorch 2.8.0+cu128 (Blackwell sm_120 + MiniCPM-o 4.5 pin) ..."
& $venvPip install torch==2.8.0+cu128 torchvision==0.23.0+cu128 torchaudio==2.8.0+cu128 --index-url https://download.pytorch.org/whl/cu128
if ($LASTEXITCODE -ne 0) { throw "Failed to install PyTorch 2.8.0+cu128" }

Write-Host "Verifying PyTorch CUDA before installing other deps ..."
$verifyFile = Join-Path $cacheDir 'verify_torch.py'
Set-Content -Path $verifyFile -Encoding UTF8 -Value @'
import torch
assert torch.cuda.is_available(), "CUDA unavailable"
print("TORCH:", torch.__version__, "CUDA:", torch.version.cuda, "GPU:", torch.cuda.get_device_name(0), "CC:", torch.cuda.get_device_capability(0))
assert "2.8.0+cu128" in torch.__version__, f"Unexpected torch version: {torch.__version__}"
'@
& $venvPy $verifyFile
if ($LASTEXITCODE -ne 0) { throw "PyTorch CUDA verification failed" }

# Pin torch family so downstream requirements cannot downgrade/upgrade cu128 wheels
$reqFile = Join-Path $miniRoot 'server\requirements.txt'
$constraintFile = Join-Path $cacheDir 'torch-constraints.txt'
$genConsFile = Join-Path $cacheDir 'gen_constraints.py'
Set-Content -Path $genConsFile -Encoding UTF8 -Value @'
import sys, torch, torchvision, torchaudio
with open(sys.argv[1], "w", encoding="utf-8") as f:
    f.write(f"torch=={torch.__version__}\n")
    f.write(f"torchvision=={torchvision.__version__}\n")
    f.write(f"torchaudio=={torchaudio.__version__}\n")
'@
& $venvPy $genConsFile $constraintFile
if ($LASTEXITCODE -ne 0) { throw "Failed to write torch constraints" }

Write-Host "Installing server & model dependencies (Tsinghua mirror, torch pinned) ..."
& $venvPip install -i https://pypi.tuna.tsinghua.edu.cn/simple -c $constraintFile -r $reqFile
if ($LASTEXITCODE -ne 0) { throw "Failed to install requirements" }

Write-Host "Final verification of PyTorch & key imports ..."
$finalVerify = Join-Path $cacheDir 'verify_all.py'
Set-Content -Path $finalVerify -Encoding UTF8 -Value @'
import torch
assert torch.cuda.is_available(), "CUDA unavailable"
assert "2.8.0+cu128" in torch.__version__, f"Unexpected torch version: {torch.__version__}"
import transformers, bitsandbytes, minicpmo_utils, modelscope, fastapi
print("FINAL OK:", torch.__version__, torch.cuda.get_device_name(0), torch.cuda.get_device_capability(0), "transformers:", transformers.__version__)
'@
& $venvPy $finalVerify
if ($LASTEXITCODE -ne 0) { throw "Final verification failed" }

Write-Host "Setup complete!"
