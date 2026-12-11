# 把 GPT-SoVITS 和 RVC 整合包裡「推論需要」的部分複製到 engines\，讓整個專案可以整包搬到別台電腦。
# 訓練用的底模、資料集、logs、asr 都不帶；UVR5 只帶音效板「去掉背景音樂」用的 HP5 一個模型。可以重複執行（robocopy 只複製有變動的檔案）。
#
#   powershell -ExecutionPolicy Bypass -File scripts\copy_engines.ps1 `
#       -GptSovits D:\GPT-SoVITS-v2pro-20250604 -Rvc D:\RVC
#   -Dest engines-cu128   複製到別的資料夾（換引擎版本時先放旁邊測，不蓋掉正在用的 engines\）
param(
    [Parameter(Mandatory)] [string]$GptSovits,
    [Parameter(Mandatory)] [string]$Rvc,
    [string]$Dest = "engines"
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$destDir = if ([IO.Path]::IsPathRooted($Dest)) { $Dest } else { Join-Path $root $Dest }
$dstG = Join-Path $destDir "gpt-sovits"
$dstR = Join-Path $destDir "rvc"

function Copy-Tree($src, $dst, [string[]]$xd = @(), [string[]]$xf = @()) {
    $rc = @($src, $dst, "/E", "/NFL", "/NDL", "/NJH", "/NP", "/MT:16", "/XD", "__pycache__") + $xd
    if ($xf.Count) { $rc += @("/XF") + $xf }
    robocopy @rc | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "複製 $src 失敗（robocopy 代碼 $LASTEXITCODE）" }
}
function Copy-Files($src, $dst, [string[]]$names) {
    robocopy $src $dst @names /NFL /NDL /NJH /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "複製 $src 的檔案失敗" }
}

Write-Host "GPT-SoVITS：$GptSovits → $dstG"
Copy-Files $GptSovits $dstG @("*.py", "LICENSE", "weight.json")
Copy-Tree (Join-Path $GptSovits "GPT_SoVITS") (Join-Path $dstG "GPT_SoVITS") `
    -xd @("gsv-v4-pretrained", "gsv-v2final-pretrained", "models--nvidia--bigvgan_v2_24khz_100band_256x") `
    -xf @("s2Gv3.pth", "s2G488k.pth", "s2D488k.pth", "s1bert25hz-2kh-longer-epoch=68e-step=50232.ckpt", "s2Dv2Pro.pth", "s2Dv2ProPlus.pth")
Copy-Tree (Join-Path $GptSovits "tools") (Join-Path $dstG "tools") -xd @("asr", "uvr5")
Copy-Tree (Join-Path $GptSovits "runtime") (Join-Path $dstG "runtime")
# WebUI 會在 runtime 寫入指回原資料夾的絕對路徑；改成相對路徑（以 site-packages 為基準），整包搬走才不會壞
$usersPth = Join-Path $dstG "runtime\Lib\site-packages\users.pth"
[IO.File]::WriteAllLines($usersPth, @("../../..", "../../../GPT_SoVITS/BigVGAN", "../../../tools", "../../../GPT_SoVITS"))

Write-Host "RVC：$Rvc → $dstR"
Copy-Files $Rvc $dstR @(".env", "LICENSE")
foreach ($d in "infer", "configs", "tools", "i18n", "assets\hubert", "assets\rmvpe", "runtime") {
    Copy-Tree (Join-Path $Rvc $d) (Join-Path $dstR $d)
}
New-Item -ItemType Directory -Force (Join-Path $dstR "assets\weights"), (Join-Path $dstR "logs") | Out-Null
# 音效板「去掉背景音樂」：UVR5 的 HP5_only_main_vocal（程式碼在 infer\ 裡已經帶了）
Copy-Files (Join-Path $Rvc "assets\uvr5_weights") (Join-Path $dstR "assets\uvr5_weights") @("HP5_only_main_vocal.pth")

Write-Host "完成。$destDir 大小："
"{0:N1} GB" -f ((Get-ChildItem $destDir -Recurse -File | Measure-Object Length -Sum).Sum / 1GB)
