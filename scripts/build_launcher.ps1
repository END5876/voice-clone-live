# 建置最上層的「變聲裊器.exe」（launcher\launcher.cs → 雙擊打開程式，不開主控台）。
# 用 Windows 內建 .NET Framework 4 的 csc.exe，不用另外裝 Visual Studio。圖示是 assets\app.ico。
#
#   powershell -ExecutionPolicy Bypass -File scripts\build_launcher.ps1
param()
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$csc = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if (-not (Test-Path $csc)) { $csc = Join-Path $env:WINDIR "Microsoft.NET\Framework\v4.0.30319\csc.exe" }
if (-not (Test-Path $csc)) { throw "找不到 csc.exe（.NET Framework 4）" }
$name = "變聲裊器.exe"
$tmp = Join-Path $root "dist\launcher.exe"          # csc 的輸出路徑用英文，編好再改名
New-Item -ItemType Directory -Force (Split-Path $tmp) | Out-Null
& $csc /nologo /codepage:65001 /target:winexe /optimize+ /platform:anycpu `
    "/win32icon:$(Join-Path $root 'assets\app.ico')" "/out:$tmp" `
    /reference:System.Windows.Forms.dll /reference:System.Drawing.dll (Join-Path $root "launcher\launcher.cs")
if ($LASTEXITCODE) { throw "編譯失敗" }
Move-Item -Force $tmp (Join-Path $root $name)
Write-Host "完成：$name"
