"""設定引導用到的 Windows 小功能：建立桌面捷徑、打開麥克風權限設定。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

APP_NAME = "變聲裊器"
SHORTCUT_NAME = f"{APP_NAME}.lnk"
OLD_SHORTCUT = "voice-clone-live.lnk"      # 改名前建立的捷徑，建新的時候順便刪掉，桌面上才不會有兩個

# 桌面位置用 GetFolderPath 問（桌面可能被 OneDrive 搬走）；路徑從環境變數傳進去，不用處理引號。
# 指向 start.bat（沒有 exe 的開發環境）時 WindowStyle 7 = 最小化：黑色視窗縮在工作列，不擋畫面
_PS_SHORTCUT = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$desk = [Environment]::GetFolderPath('Desktop')
$old = Join-Path $desk $env:VCL_OLD
if (Test-Path -LiteralPath $old) { Remove-Item -LiteralPath $old -Force }
$p = Join-Path $desk $env:VCL_NAME
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($p)
$s.TargetPath = $env:VCL_TARGET
$s.WorkingDirectory = $env:VCL_DIR
if ($env:VCL_TARGET -like '*.bat') { $s.WindowStyle = 7 }
$s.Description = $env:VCL_APP
$s.Save()
Write-Output $p
"""


def create_desktop_shortcut(root: Path) -> str:
    """在桌面建立指向「變聲裊器.exe」的捷徑（沒有 exe 時指向 start.bat），已經有就覆蓋。回傳捷徑路徑。"""
    if sys.platform != "win32":
        raise ValueError("只有 Windows 能建立桌面捷徑")
    root = Path(root).resolve()
    exe = root / f"{APP_NAME}.exe"
    target = exe if exe.exists() else root / "start.bat"
    env = {**os.environ, "VCL_NAME": SHORTCUT_NAME, "VCL_OLD": OLD_SHORTCUT, "VCL_APP": APP_NAME,
           "VCL_TARGET": str(target), "VCL_DIR": str(root)}
    try:
        r = subprocess.run(  # noqa: S603 — 固定的指令，路徑從環境變數傳
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _PS_SHORTCUT],
            env=env, capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f"沒辦法建立桌面捷徑（{e}）。可以自己對「{APP_NAME}」按右鍵「傳送到 → 桌面（建立捷徑）」") from e
    out = r.stdout.decode("utf-8", "replace").strip()
    if r.returncode != 0 or not out:
        why = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ValueError(f"沒辦法建立桌面捷徑（{why[0] if why else r.returncode}）。"
                         f"可以自己對「{APP_NAME}」按右鍵「傳送到 → 桌面（建立捷徑）」")
    return out.splitlines()[-1]


def open_mic_privacy():
    """打開 Windows 的「隱私權 → 麥克風」設定頁。"""
    if sys.platform != "win32":
        raise ValueError("只有 Windows 有這個設定頁")
    os.startfile("ms-settings:privacy-microphone")  # noqa: S606 — 固定的系統設定頁
