# 下載 ffmpeg.exe 到 engines\ffmpeg\（打包給別人用：對方的電腦通常沒有裝）。可以重複執行（會換成最新版）。
# 用 BtbN 的 LGPL 版（https://github.com/BtbN/FFmpeg-Builds，ffmpeg 官網列的 Windows 版之一），授權檔一起放。
#
#   powershell -ExecutionPolicy Bypass -File scripts\get_ffmpeg.ps1
param()
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"   # 進度條會讓 Invoke-WebRequest 慢很多
$root = Split-Path -Parent $PSScriptRoot
$dst = Join-Path $root "engines\ffmpeg"
$tmp = Join-Path $env:TEMP ("vcl-ffmpeg-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force $dst, $tmp | Out-Null
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$name = "ffmpeg-master-latest-win64-lgpl.zip"
$base = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest"
$zip = Join-Path $tmp $name
try {
    Write-Host "下載 ffmpeg…"
    Invoke-WebRequest "$base/$name" -OutFile $zip -UseBasicParsing
    $sums = Join-Path $tmp "checksums.sha256"
    Invoke-WebRequest "$base/checksums.sha256" -OutFile $sums -UseBasicParsing
    $line = Get-Content $sums | Where-Object { $_ -match ("\s\*?" + [regex]::Escape($name) + "$") } | Select-Object -First 1
    if (-not $line) { throw "檢查碼清單裡沒有 $name" }
    if ((Get-FileHash $zip -Algorithm SHA256).Hash -ne ($line -split "\s+")[0]) { throw "ffmpeg 下載不完整（檢查碼不對），再執行一次" }
    Expand-Archive $zip -DestinationPath $tmp -Force
    $src = Get-ChildItem $tmp -Directory | Select-Object -First 1
    Copy-Item (Join-Path $src.FullName "bin\ffmpeg.exe") $dst -Force
    Copy-Item (Join-Path $src.FullName "LICENSE.txt") $dst -Force
} finally {
    Remove-Item $tmp -Recurse -Force
}
& (Join-Path $dst "ffmpeg.exe") -hide_banner -version | Select-Object -First 1
Write-Host "完成：$dst"
