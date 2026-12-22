[CmdletBinding()]
param(
    [ValidateSet('auto', 'modelscope', 'huggingface', 'hf-mirror')]
    [string]$Source = 'auto',
    [string]$RepoModelScope = 'OpenBMB/MiniCPM-o-4_5',
    [string]$RepoHuggingFace = 'openbmb/MiniCPM-o-4_5',
    [string]$TargetSubDir = 'MiniCPM-o-4_5'
)

$ErrorActionPreference = 'Stop'

$miniRoot = Split-Path -Parent $PSScriptRoot
$venvPy = Join-Path $miniRoot '.venv\Scripts\python.exe'
$modelsRoot = Join-Path $miniRoot 'models'
$cacheRoot = Join-Path $modelsRoot '.cache'
$targetDir = Join-Path $modelsRoot $TargetSubDir

if (-not (Test-Path -LiteralPath $venvPy)) {
    throw "Virtual environment missing at $venvPy. Run setup-pc-env.ps1 first."
}

New-Item -ItemType Directory -Force -Path $modelsRoot, $cacheRoot, $targetDir | Out-Null

# Keep ALL caches inside MiniCPM-o/models/.cache (never pollute C:)
$env:HF_HOME = Join-Path $cacheRoot 'hf'
$env:HUGGINGFACE_HUB_CACHE = Join-Path $cacheRoot 'hf\hub'
$env:MODELSCOPE_CACHE = Join-Path $cacheRoot 'modelscope'
$env:TMP = Join-Path $cacheRoot 'tmp'
$env:TEMP = $env:TMP
New-Item -ItemType Directory -Force -Path $env:HF_HOME, $env:HUGGINGFACE_HUB_CACHE, $env:MODELSCOPE_CACHE, $env:TMP | Out-Null

$savedHttpProxy = $env:HTTP_PROXY
$savedHttpsProxy = $env:HTTPS_PROXY
$savedAllProxy = $env:ALL_PROXY

$probeScript = @'
import os, sys, time, json, urllib.request

def probe(name, url, proxy=None, max_bytes=2*1024*1024, timeout=12):
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "MiniCPM-o-downloader/1.0"})
    t0 = time.perf_counter()
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            data = resp.read(max_bytes)
            dt = max(time.perf_counter() - t0, 1e-3)
            mbps = (len(data) / (1024*1024)) / dt
            return {"name": name, "ok": status < 400 and len(data) > 0, "status": status, "bytes": len(data), "seconds": round(dt, 3), "mb_per_s": round(mbps, 3), "proxy": proxy or "direct"}
    except Exception as e:
        return {"name": name, "ok": False, "error": str(e), "proxy": proxy or "direct"}

ms_repo = sys.argv[1]
hf_repo = sys.argv[2]
proxy = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else None

# Probe config/model weights header or small file (vocab / tokenizer) for throughput estimate
candidates = [
    ("modelscope", f"https://www.modelscope.cn/api/v1/models/{ms_repo}/repo?Revision=master&FilePath=tokenizer.json", None),
    ("huggingface", f"https://huggingface.co/{hf_repo}/resolve/main/tokenizer.json", proxy),
    ("hf-mirror", f"https://hf-mirror.com/{hf_repo}/resolve/main/tokenizer.json", None),
]
results = [probe(n, u, p) for n, u, p in candidates]
print(json.dumps(results, ensure_ascii=False))
'@

$chosen = $Source
if ($Source -eq 'auto') {
    Write-Host "Probing download sources (ModelScope direct, HuggingFace proxy, HF-Mirror direct) ..."
    $probeFile = Join-Path $cacheRoot 'probe_sources.py'
    Set-Content -Path $probeFile -Value $probeScript -Encoding UTF8
    $proxyArg = if ($savedHttpsProxy) { $savedHttpsProxy } elseif ($savedHttpProxy) { $savedHttpProxy } else { '' }
    $probeJson = & $venvPy $probeFile $RepoModelScope $RepoHuggingFace $proxyArg
    Write-Host "Probe results: $probeJson"
    $results = $probeJson | ConvertFrom-Json
    $ok = @($results | Where-Object { $_.ok } | Sort-Object -Property @{Expression='mb_per_s'; Descending=$true})
    if ($ok.Count -eq 0) {
        throw "All download sources failed probe: $probeJson"
    }
    $chosen = $ok[0].name
    Write-Host ("Selected fastest source: {0} ({1} MB/s, {2})" -f $chosen, $ok[0].mb_per_s, $ok[0].proxy)
}

Write-Host "Downloading to $targetDir using source=$chosen ..."

if ($chosen -eq 'modelscope') {
    Remove-Item Env:HTTP_PROXY, Env:HTTPS_PROXY, Env:ALL_PROXY, Env:http_proxy, Env:https_proxy, Env:all_proxy -ErrorAction SilentlyContinue
    $dlFile = Join-Path $cacheRoot 'dl_modelscope.py'
    Set-Content -Path $dlFile -Encoding UTF8 -Value @"
from modelscope import snapshot_download
p = snapshot_download(
    '$RepoModelScope',
    local_dir=r'$targetDir',
    ignore_file_pattern=['*.mp4', '*.png'],
)
print('DOWNLOADED_TO:', p)
"@
    & $venvPy $dlFile
} elseif ($chosen -eq 'huggingface') {
    $env:HTTP_PROXY = $savedHttpProxy
    $env:HTTPS_PROXY = $savedHttpsProxy
    $env:ALL_PROXY = $savedAllProxy
    Remove-Item Env:HF_ENDPOINT -ErrorAction SilentlyContinue
    $dlPy = @"
from huggingface_hub import snapshot_download
p = snapshot_download(repo_id='$RepoHuggingFace', local_dir=r'$targetDir')
print('DOWNLOADED_TO:', p)
"@
    & $venvPy -c $dlPy
} elseif ($chosen -eq 'hf-mirror') {
    Remove-Item Env:HTTP_PROXY, Env:HTTPS_PROXY, Env:ALL_PROXY -ErrorAction SilentlyContinue
    $env:HF_ENDPOINT = 'https://hf-mirror.com'
    $dlPy = @"
from huggingface_hub import snapshot_download
p = snapshot_download(repo_id='$RepoHuggingFace', local_dir=r'$targetDir')
print('DOWNLOADED_TO:', p)
"@
    & $venvPy -c $dlPy
}

if ($LASTEXITCODE -ne 0) {
    throw "Model download failed from source=$chosen"
}
Write-Host "Model download complete: $targetDir"
