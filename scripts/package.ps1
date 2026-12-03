# 打包成一個 .7z 分享出去：解壓後雙擊 start.bat 就能用。用 Windows 內建的 tar，不用另外裝 7-Zip。
#   powershell -ExecutionPolicy Bypass -File scripts\package.ps1                     # 包含 voices\ 裡所有聲音
#   powershell -ExecutionPolicy Bypass -File scripts\package.ps1 -Voices alice,bob # 只包這幾位
#   -Compression store  不壓縮，最快（檔案比較大）
#   -Compression small  壓得比較小，但要很久
param(
    [string[]]$Voices = @(),
    [ValidateSet("fast", "store", "small")] [string]$Compression = "fast",
    [string]$Out = ""
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$name = Split-Path -Leaf $root
$parent = Split-Path -Parent $root

foreach ($need in "runtime\python.exe", "engines\gpt-sovits\runtime\python.exe", "engines\rvc\runtime\python.exe") {
    if (-not (Test-Path (Join-Path $root $need))) { throw "缺少 $need。先執行 scripts\build_runtime.ps1 和 scripts\copy_engines.ps1" }
}
if (-not (Test-Path (Join-Path $root "engines\rvc\assets\uvr5_weights\HP5_only_main_vocal.pth"))) {
    throw "缺少去背景聲的模型。重新執行 scripts\copy_engines.ps1"
}
if (-not (Test-Path (Join-Path $root "engines\yt-dlp\yt-dlp.exe"))) {
    throw "缺少 engines\yt-dlp\yt-dlp.exe（音效板從網址新增用）。先執行 scripts\get_ytdlp.ps1"
}
if (-not (Get-ChildItem (Join-Path $root "models\whisper") -Recurse -Filter "model.bin" -ErrorAction SilentlyContinue)) {
    throw "models\whisper 裡沒有 Whisper 模型。先執行一次 start.bat 並切到語音克隆，讓它下載完"
}

if (-not (Test-Path (Join-Path $root "drivers\VBCABLE_Driver_Pack45\VBCABLE_Setup_x64.exe"))) {
    throw "drivers\VBCABLE_Driver_Pack45 裡沒有 VB-CABLE 安裝檔。從 https://vb-audio.com/Cable/ 下載 VBCABLE_Driver_Pack45.zip，原封不動解壓到那裡"
}

$all = Get-ChildItem (Join-Path $root "voices") -Directory | Where-Object { $_.Name -notmatch '^[_.]' } | ForEach-Object Name
if ($Voices.Count -eq 0) { $Voices = $all }
foreach ($v in $Voices) { if ($all -notcontains $v) { throw "voices\ 裡沒有 $v（有：$($all -join '、')）" } }

$items = @("app", "rvc_bridge", "scripts", "engines", "runtime", "models", "config.yaml", "main.py",
           "requirements.txt", "start.bat", "使用說明.txt", "drivers")
$members = @($items | ForEach-Object { "$name/$_" }) + @($Voices | ForEach-Object { "$name/voices/$_" })
$excludes = @("*/__pycache__", "*.pyc", "$name/engines/rvc/TEMP", "$name/engines/gpt-sovits/TEMP",
              "$name/engines/*/logs/*", "$name/runtime/Scripts")
$opt = @{ fast = "7zip:compression=lzma2,7zip:compression-level=1"; small = "7zip:compression=lzma2,7zip:compression-level=6";
          store = "7zip:compression=store" }[$Compression]

if (-not $Out) { $Out = Join-Path $root ("dist\$name-" + (Get-Date -Format "yyyyMMdd") + ".7z") }
New-Item -ItemType Directory -Force (Split-Path -Parent $Out) | Out-Null
if (Test-Path $Out) { Remove-Item $Out }

Write-Host "打包 $($Voices.Count) 個聲音：$($Voices -join '、')"
Write-Host "輸出：$Out（約 15 GB 的檔案，要等一段時間）"
# tar 壓 7z 時會先把整包寫到暫存檔（約 10 GB），預設在 C 槽的 %TEMP%；改放到輸出檔旁邊
$tmpDir = Join-Path (Split-Path -Parent $Out) "tmp"
New-Item -ItemType Directory -Force $tmpDir | Out-Null
$env:TMP = $tmpDir; $env:TEMP = $tmpDir
$tarArgs = @("--format", "7zip", "--options", $opt) + ($excludes | ForEach-Object { "--exclude", $_ }) + @("-cf", $Out) + $members
Push-Location $parent
try { & "$env:SystemRoot\System32\tar.exe" @tarArgs; if ($LASTEXITCODE) { throw "tar 失敗（代碼 $LASTEXITCODE）" } }
finally { Pop-Location }
"完成：{0:N1} GB" -f ((Get-Item $Out).Length / 1GB)
