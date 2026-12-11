# 把 VC++ 執行元件（msvcp140.dll 等）放到 runtime\ 和 engines\rvc\runtime\ 的 python.exe 旁邊。
# torch、onnxruntime、faiss 都需要；對方的電腦沒裝過「Visual C++ 可轉散發套件」的話會啟動失敗。
# 來源是 Visual Studio（Build Tools）附的可轉散布檔案，微軟允許跟著程式一起放。
#
#   powershell -ExecutionPolicy Bypass -File scripts\add_vcredist.ps1
param([string]$Redist = "")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if (-not $Redist) {
    $Redist = Get-ChildItem "${env:ProgramFiles(x86)}\Microsoft Visual Studio\2022\*\VC\Redist\MSVC\14.*\x64",
                            "$env:ProgramFiles\Microsoft Visual Studio\2022\*\VC\Redist\MSVC\14.*\x64" -Directory -ErrorAction SilentlyContinue |
        Sort-Object FullName | Select-Object -Last 1 -ExpandProperty FullName
}
if (-not $Redist) { throw "找不到 Visual Studio 2022 的可轉散布檔案（VC\Redist\MSVC\14.*\x64）。安裝 Build Tools 的 C++ 工具，或用 -Redist 指定資料夾" }
$dlls = @(Get-ChildItem (Join-Path $Redist "Microsoft.VC143.CRT"), (Join-Path $Redist "Microsoft.VC143.OpenMP") -Filter "*.dll")
foreach ($d in "runtime", "engines\rvc\runtime") {
    $dst = Join-Path $root $d
    if (-not (Test-Path (Join-Path $dst "python.exe"))) { Write-Host "略過 $d（沒有 python.exe）"; continue }
    $dlls | Copy-Item -Destination $dst -Force
    Write-Host "$d：$($dlls.Count) 個檔案"
}
