# 打包成一個 .rar 分享出去：解壓後雙擊「變聲裊器.exe」就能用。用 WinRAR 的 Rar.exe（Windows 內建 tar 壓 7z 太慢）；
# 收到的人用 Windows 11 檔案總管或 WinRAR 解壓都可以。
#   powershell -ExecutionPolicy Bypass -File scripts\package.ps1                     # 包含 voices\ 裡所有聲音
#   powershell -ExecutionPolicy Bypass -File scripts\package.ps1 -Voices alice,bob # 只包這幾位
#   -Compression store  不壓縮，最快（檔案比較大）
#   -Compression small  壓得比較小，但要很久
#   -Edition rvc        只有即時變聲的版本：不放語音克隆引擎和它用的套件（清單在 scripts\slim_rvc.txt），聲音只放 voice.yaml 和 rvc\
#   -NoVoices           本體包：不放任何聲音，聲音另外用聲音包給（打包工具的「聲音包」）
#   -DryRun             只列出會放進去的東西和大小，不打包
param(
    [string[]]$Voices = @(),
    [ValidateSet("full", "rvc")] [string]$Edition = "full",
    [ValidateSet("fast", "store", "small")] [string]$Compression = "fast",
    [string]$Out = "",
    [switch]$NoVoices,
    [switch]$DryRun
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$name = Split-Path -Leaf $root
$parent = Split-Path -Parent $root

$rvcOnly = $Edition -eq "rvc"
$needs = @("runtime\python.exe", "engines\rvc\runtime\python.exe")
if (-not $rvcOnly) { $needs += "engines\gpt-sovits\runtime\python.exe" }
foreach ($need in $needs) {
    if (-not (Test-Path (Join-Path $root $need))) { throw "缺少 $need。先執行 scripts\build_runtime.ps1 和 scripts\copy_engines.ps1" }
}
if (-not (Test-Path (Join-Path $root "engines\rvc\assets\uvr5_weights\HP5_only_main_vocal.pth"))) {
    throw "缺少去背景聲的模型。重新執行 scripts\copy_engines.ps1"
}
if (-not (Test-Path (Join-Path $root "engines\yt-dlp\yt-dlp.exe"))) {
    throw "缺少 engines\yt-dlp\yt-dlp.exe（音效板從網址新增用）。先執行 scripts\get_ytdlp.ps1"
}
if (-not (Test-Path (Join-Path $root "app\update_key.pub"))) {
    throw "缺少 app\update_key.pub（驗證更新檔的公鑰），沒有它對方就不能一鍵更新。執行 scripts\dev\make_update.py --new-key"
}
if (-not (Test-Path (Join-Path $root "engines\ffmpeg\ffmpeg.exe"))) {
    throw "缺少 engines\ffmpeg\ffmpeg.exe。先執行 scripts\get_ffmpeg.ps1"
}
foreach ($d in "runtime", "engines\rvc\runtime") {
    if (-not (Test-Path (Join-Path $root "$d\msvcp140.dll"))) {
        throw "$d 裡沒有 VC++ 執行元件，沒裝過的電腦會打不開。先執行 scripts\add_vcredist.ps1"
    }
}
if (-not $rvcOnly -and -not (Get-ChildItem (Join-Path $root "models\whisper") -Recurse -Filter "model.bin" -ErrorAction SilentlyContinue)) {
    throw "models\whisper 裡沒有 Whisper 模型。先執行一次 start.bat 並切到語音克隆，讓它下載完"
}

# 每次打包都重新建置啟動程式（變聲裊器.exe），圖示和文字才會是最新的
if (-not $DryRun) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "build_launcher.ps1")
    if ($LASTEXITCODE) { throw "建置 變聲裊器.exe 失敗" }
}
if (-not (Test-Path (Join-Path $root "變聲裊器.exe"))) { throw "缺少 變聲裊器.exe。先執行 scripts\build_launcher.ps1" }

if (-not (Test-Path (Join-Path $root "drivers\VBCABLE_Driver_Pack45\VBCABLE_Setup_x64.exe"))) {
    throw "drivers\VBCABLE_Driver_Pack45 裡沒有 VB-CABLE 安裝檔。從 https://vb-audio.com/Cable/ 下載 VBCABLE_Driver_Pack45.zip，原封不動解壓到那裡"
}

$all = Get-ChildItem (Join-Path $root "voices") -Directory | Where-Object { $_.Name -notmatch '^[_.]' } | ForEach-Object Name
# 用 powershell -File 執行時 -Voices a,b 會變成一個字串 "a,b"，自己拆開
$Voices = @($Voices | ForEach-Object { $_ -split "," } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
$picked = $Voices.Count -gt 0
if (-not $picked) { $Voices = $all }
if ($NoVoices) { $Voices = @(); $picked = $false }
foreach ($v in $Voices) { if ($all -notcontains $v) { throw "voices\ 裡沒有 $v（有：$($all -join '、')）" } }
# 有沒有即時變聲的模型（跟 app\voices.py 一樣：rvc\ 底下有 .pth）
function Test-Rvc($v) { [bool](Get-ChildItem (Join-Path $root "voices\$v\rvc") -Filter "*.pth" -ErrorAction SilentlyContinue) }

# start.bat 是有主控台的備用啟動方式（exe 被防毒擋住、要看即時輸出時）
$items = @("變聲裊器.exe", "app", "rvc_bridge", "scripts", "runtime", "config.yaml", "main.py",
           "requirements.txt", "start.bat", "使用說明.txt", "疑難排解-給AI看.md", "drivers")
if ($rvcOnly) {
    $items += @("engines/rvc", "engines/yt-dlp", "engines/ffmpeg")
    $noRvc = @($Voices | Where-Object { -not (Test-Rvc $_) })
    if ($picked -and $noRvc) { throw "這些聲音沒有即時變聲的模型，不能放進只有即時變聲的版本：$($noRvc -join '、')" }
    if ($noRvc) { Write-Host "略過只有語音克隆的聲音：$($noRvc -join '、')" }
    $Voices = @($Voices | Where-Object { Test-Rvc $_ })
    # 每個聲音只放 voice.yaml 和 rvc\（ref.wav、GPT-SoVITS 權重是語音克隆用的）
    $voiceMembers = @($Voices | ForEach-Object {
        $v = $_
        @("rvc") + @(if (Test-Path (Join-Path $root "voices\$v\voice.yaml")) { "voice.yaml" }) | ForEach-Object { "$name/voices/$v/$_" }
    })
} else {
    $items += @("engines", "models")
    $voiceMembers = @($Voices | ForEach-Object { "$name/voices/$_" })
}
$members = @($items | ForEach-Object { "$name/$_" }) + $voiceMembers
$excludes = @("*/__pycache__", "*.pyc", "$name/engines/rvc/TEMP", "$name/engines/gpt-sovits/TEMP",
              "$name/engines/*/logs/*", "$name/runtime/Scripts", "$name/scripts/dev")
if ($rvcOnly) {
    # 只有即時變聲用不到的套件（Whisper、torch CPU 版、引擎附的訓練工具…）
    $slim = @(Get-Content (Join-Path $PSScriptRoot "slim_rvc.txt") -Encoding UTF8 | ForEach-Object { $_.Trim() } | Where-Object { $_ -and -not $_.StartsWith("#") })
    foreach ($s in $slim) { if (-not (Test-Path (Join-Path $root $s))) { Write-Host "（瘦身清單裡的 $s 本來就沒有，略過）" } }
    $excludes += @($slim | ForEach-Object { "$name/$_" })
}
# WinRAR 壓縮等級：-m0 不壓縮、-m1 最快、-m5 最好
$opt = @{ fast = "1"; small = "5"; store = "0" }[$Compression]

if ($DryRun) {
    # 大小是沒壓縮前的；__pycache__、TEMP、logs 這些會排除的沒有扣掉，實際會小一點
    $total = 0
    foreach ($m in $members) {
        $p = Join-Path $parent ($m -replace "/", "\")
        $size = if (Test-Path $p -PathType Leaf) { (Get-Item $p).Length }
                else { (Get-ChildItem $p -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum }
        if ($rvcOnly -and (Test-Path $p -PathType Container)) {
            foreach ($s in $slim) {
                $sp = Join-Path $root ($s -replace "/", "\")
                if ($sp.StartsWith($p + "\") -and (Test-Path $sp)) { $size -= (Get-ChildItem $sp -Recurse -File -Force | Measure-Object Length -Sum).Sum }
            }
        }
        $total += $size
        "{0,8:N2} GB  {1}" -f ($size / 1GB), $m
    }
    "合計（壓縮前）：{0:N1} GB，{1} 個聲音" -f ($total / 1GB), $Voices.Count
    return
}

$rar = @("$env:ProgramFiles\WinRAR\Rar.exe", "${env:ProgramFiles(x86)}\WinRAR\Rar.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $rar) { throw "找不到 WinRAR（C:\Program Files\WinRAR\Rar.exe）。先安裝 WinRAR" }

if (-not $Out -and $rvcOnly) {
    $kind = if ($NoVoices) { "本體" } else { "含聲音" }
    $Out = Join-Path $root ("dist\變聲裊器-$kind-" + (Get-Date -Format "yyyyMMdd") + ".rar")
}
if (-not $Out) { $Out = Join-Path $root ("dist\$name-" + (Get-Date -Format "yyyyMMdd") + ".rar") }
New-Item -ItemType Directory -Force (Split-Path -Parent $Out) | Out-Null
if (Test-Path $Out) { Remove-Item $Out }

$label = if ($rvcOnly) { "只有即時變聲的版本" } else { "完整版" }
if ($Voices.Count) { Write-Host "打包$label，$($Voices.Count) 個聲音：$($Voices -join '、')" } else { Write-Host "打包$label，不含聲音" }
Write-Host "輸出：$Out（檔案很大，要等一段時間）"
# RAR5 格式（Windows 11 檔案總管也能直接解）；從上一層執行，壓縮檔裡的路徑以 voice-clone-live\ 開頭
# 一定要 -r0 不能 -r：-r 會把 main.py、config.yaml 這種單一檔名當成「每一層都找」，把 .venv、engines\gpt-sovits 裡同名的檔案也帶進來
# -x 排除：資料夾本身和裡面的檔案都要寫，RAR 才會整個略過
$rarExcludes = @($excludes | ForEach-Object { $p = $_ -replace "/", "\"; "-x$p"; "-x$p\*" })
$rarArgs = @("a", "-r0","-ma5", "-m$opt", "-mt$([Environment]::ProcessorCount)", "-idc") + $rarExcludes +
           @("--", $Out) + @($members | ForEach-Object { $_ -replace "/", "\" })
Push-Location $parent
try { & $rar @rarArgs; if ($LASTEXITCODE) { throw "WinRAR 失敗（代碼 $LASTEXITCODE）" } }
finally { Pop-Location }
"完成：{0:N1} GB" -f ((Get-Item $Out).Length / 1GB)
