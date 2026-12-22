[CmdletBinding()]
param(
    [switch]$Force
)

$ErrorActionPreference = 'Stop'

$miniRoot = Split-Path -Parent $PSScriptRoot
$venvPy = Join-Path $miniRoot '.venv\Scripts\python.exe'
$modelsRoot = Join-Path $miniRoot 'models'
$cacheRoot = Join-Path $modelsRoot '.cache'

if (-not (Test-Path -LiteralPath $venvPy)) {
    throw "Virtual environment missing at $venvPy. Run setup-pc-env.ps1 first."
}

New-Item -ItemType Directory -Force -Path $modelsRoot, $cacheRoot | Out-Null

# Keep ALL caches inside MiniCPM-o/models/.cache
$env:HF_HOME = Join-Path $cacheRoot 'hf'
$env:HUGGINGFACE_HUB_CACHE = Join-Path $cacheRoot 'hf\hub'
$env:MODELSCOPE_CACHE = Join-Path $cacheRoot 'modelscope'
$env:TMP = Join-Path $cacheRoot 'tmp'
$env:TEMP = $env:TMP
New-Item -ItemType Directory -Force -Path $env:HF_HOME, $env:HUGGINGFACE_HUB_CACHE, $env:MODELSCOPE_CACHE, $env:TMP | Out-Null

# Clear proxy env vars so domestic mirrors connect directly
Remove-Item Env:HTTP_PROXY, Env:HTTPS_PROXY, Env:ALL_PROXY, Env:http_proxy, Env:https_proxy, Env:all_proxy -ErrorAction SilentlyContinue
$env:HF_ENDPOINT = 'https://hf-mirror.com'

$svDir = Join-Path $modelsRoot 'sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17'
$spkDir = Join-Path $modelsRoot 'speaker_id'
$voxDir = Join-Path $modelsRoot 'VoxCPM-0.5B'

$dlScript = @"
import os
from pathlib import Path
from modelscope import snapshot_download as ms_download
from huggingface_hub import snapshot_download as hf_download, hf_hub_download

force = $($Force.IsPresent.ToString())
sv_dir = Path(r'$svDir')
spk_dir = Path(r'$spkDir')
vox_dir = Path(r'$voxDir')

# 1. SenseVoice-Small ONNX (sherpa-onnx INT8)
if force or not (sv_dir / 'model.int8.onnx').exists() or not (sv_dir / 'tokens.txt').exists():
    print('[1/3] Downloading SenseVoice-Small ONNX (INT8) from hf-mirror...')
    sv_dir.mkdir(parents=True, exist_ok=True)
    hf_download(
        repo_id='csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17',
        local_dir=str(sv_dir),
        allow_patterns=['model.int8.onnx', 'tokens.txt', 'configuration.json'],
    )
else:
    print('[1/3] SenseVoice-Small ONNX already present:', sv_dir)

# 2. 3D-Speaker CAM++ ONNX (~28 MB)
spk_file = spk_dir / '3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx'
if force or not spk_file.exists():
    print('[2/3] Downloading CAM++ Speaker ID ONNX from hf-mirror...')
    spk_dir.mkdir(parents=True, exist_ok=True)
    hf_hub_download(
        repo_id='csukuangfj/speaker-embedding-models',
        filename='3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx',
        local_dir=str(spk_dir),
    )
else:
    print('[2/3] CAM++ Speaker ID ONNX already present:', spk_file)

# 3. VoxCPM-0.5B (OpenBMB)
if force or not (vox_dir / 'config.json').exists() or not (vox_dir / 'pytorch_model.bin').exists() and not (vox_dir / 'model.safetensors').exists():
    print('[3/3] Downloading OpenBMB/VoxCPM-0.5B from ModelScope...')
    vox_dir.mkdir(parents=True, exist_ok=True)
    try:
        ms_download(
            'OpenBMB/VoxCPM-0.5B',
            local_dir=str(vox_dir),
            ignore_file_pattern=['*.mp4', '*.png', '*.gif'],
        )
    except Exception as exc:
        print('ModelScope failed (%s), falling back to hf-mirror...' % exc)
        hf_download(
            repo_id='openbmb/VoxCPM-0.5B',
            local_dir=str(vox_dir),
            ignore_patterns=['*.mp4', '*.png', '*.gif'],
        )
else:
    print('[3/3] VoxCPM-0.5B already present:', vox_dir)

print('ALL_PIPELINE_MODELS_READY')
"@

$dlScriptPath = Join-Path $cacheRoot 'download_pipeline_models.py'
Set-Content -Path $dlScriptPath -Value $dlScript -Encoding UTF8
& $venvPy $dlScriptPath
if ($LASTEXITCODE -ne 0) {
    throw "Pipeline model download failed with exit code $LASTEXITCODE"
}
Write-Host "Pipeline models ready under $modelsRoot"
