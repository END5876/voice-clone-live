# 下載音效板「從網址新增」要用的 yt-dlp.exe 和 deno.exe（YouTube 要 JS 執行環境）到 engines\yt-dlp\。
# 可以重複執行（會換成最新版）。程式下載失敗時也會自己執行 yt-dlp -U 更新。
#
#   powershell -ExecutionPolicy Bypass -File scripts\get_ytdlp.ps1
param()
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"   # 進度條會讓 Invoke-WebRequest 慢很多
$root = Split-Path -Parent $PSScriptRoot
$dst = Join-Path $root "engines\yt-dlp"
New-Item -ItemType Directory -Force $dst | Out-Null
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

Write-Host "下載 yt-dlp.exe…"
Invoke-WebRequest "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe" -OutFile (Join-Path $dst "yt-dlp.exe")

Write-Host "下載 deno…"
$zip = Join-Path $dst "deno.zip"
Invoke-WebRequest "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip" -OutFile $zip
Expand-Archive $zip -DestinationPath $dst -Force
Remove-Item $zip

& (Join-Path $dst "yt-dlp.exe") --version
& (Join-Path $dst "deno.exe") --version | Select-Object -First 1
Write-Host "完成：$dst"
