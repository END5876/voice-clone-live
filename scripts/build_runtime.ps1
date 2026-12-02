# 建立主程式的可攜 Python（runtime\），打包給別人用時需要；venv 搬到別台電腦會壞，所以不用 venv。
#   powershell -ExecutionPolicy Bypass -File scripts\build_runtime.ps1
#
# 內容：官方 Python 3.12 嵌入版 + requirements.txt + CPU 版 torch（只給 Silero VAD 用）
#       + nvidia-cublas-cu12（faster-whisper 用 GPU 需要；cuDNN 已經包在 ctranslate2 裡）
param([string]$PyVersion = "3.12.10")
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"   # Invoke-WebRequest 顯示進度條會慢很多
$root = Split-Path -Parent $PSScriptRoot
$rt = Join-Path $root "runtime"
$py = Join-Path $rt "python.exe"
$tmp = Join-Path $env:TEMP "vcl-runtime"
New-Item -ItemType Directory -Force $tmp | Out-Null

if (-not (Test-Path $py)) {
    Write-Host "下載 Python $PyVersion 嵌入版…"
    $zip = Join-Path $tmp "python-embed.zip"
    Invoke-WebRequest "https://www.python.org/ftp/python/$PyVersion/python-$PyVersion-embed-amd64.zip" -OutFile $zip
    Expand-Archive $zip $rt -Force
}

# ._pth 決定 sys.path：打開 site（才有 site-packages），並加上專案資料夾（..）讓 import app 找得到
$pth = Get-ChildItem $rt -Filter "python3*._pth" | Select-Object -First 1
$lines = Get-Content $pth.FullName | ForEach-Object { if ($_ -eq "#import site") { "import site" } else { $_ } }
if ($lines -notcontains "..") { $lines += ".." }
[IO.File]::WriteAllLines($pth.FullName, $lines)

if (-not (Test-Path (Join-Path $rt "Scripts\pip.exe"))) {
    Write-Host "安裝 pip…"
    $getpip = Join-Path $tmp "get-pip.py"
    Invoke-WebRequest "https://bootstrap.pypa.io/get-pip.py" -OutFile $getpip
    & $py $getpip --no-warn-script-location
    if ($LASTEXITCODE) { throw "pip 安裝失敗" }
}

Write-Host "安裝套件（約 2 GB，要幾分鐘）…"
& $py -m pip install --no-warn-script-location torch torchaudio --index-url https://download.pytorch.org/whl/cpu
if ($LASTEXITCODE) { throw "torch 安裝失敗" }
& $py -m pip install --no-warn-script-location -r (Join-Path $root "requirements.txt") nvidia-cublas-cu12
if ($LASTEXITCODE) { throw "套件安裝失敗" }

& $py -c "import app.config, faster_whisper, silero_vad, sounddevice, uvicorn, websockets; print('runtime OK')"
if ($LASTEXITCODE) { throw "runtime 檢查失敗" }
"{0:N1} GB" -f ((Get-ChildItem $rt -Recurse -File | Measure-Object Length -Sum).Sum / 1GB)
