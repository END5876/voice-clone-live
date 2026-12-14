"""回報問題：把紀錄、設定、電腦資訊打包成一個 zip，使用者傳給提供程式的人。

不放聲音檔、模型、音效（只列聲音資料夾裡有哪些檔案、多大）。放在 data/reports，只留最近 KEEP 個。
程式出錯關掉時（main.py）也會打包一次，不用叫使用者自己找 logs 資料夾。
"""
from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import subprocess
import sys
import time
import traceback
import zipfile
from pathlib import Path

LOG_FILES = ("app.log", "app.prev.log", "rvc.log", "gpt-sovits.log", "latency.csv")
MAX_LOG_BYTES = 2_000_000          # 每個紀錄只留最後 2 MB（引擎的紀錄可能很大）
KEEP = 5
PREFIX = "問題回報-"


def _tail(path: Path, limit: int = MAX_LOG_BYTES) -> bytes:
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - limit))
        data = f.read()
    if size > limit:
        data = f"（前面 {size - limit} bytes 省略）\n".encode() + data
    return data


def _memory_gb() -> float | None:
    if sys.platform != "win32":
        return None

    class MS(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    m = MS()
    m.dwLength = ctypes.sizeof(MS)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        return None
    return round(m.ullTotalPhys / 2 ** 30, 1)


def _run(cmd: list[str]) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15, errors="replace",
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return (r.stdout or "") + (r.stderr or "")
    except Exception as e:  # noqa: BLE001
        return f"執行失敗：{e}"


def system_info(root: Path) -> dict:
    info = {"windows": platform.platform(), "python": sys.version.split()[0], "cpu": platform.processor(),
            "cpu_count": os.cpu_count(), "ram_gb": _memory_gb(), "folder_ascii": str(root.resolve()).isascii()}
    try:
        du = shutil.disk_usage(root)
        info["disk_free_gb"] = round(du.free / 2 ** 30, 1)
    except OSError:
        pass
    try:
        info["version"] = json.loads((root / "app" / "version.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    eng = root / "engines"
    info["engines"] = {name: (eng / name / "runtime" / "python.exe").is_file()
                       for name in ("rvc", "gpt-sovits")}
    info["tools"] = {p: (eng / p).is_file() for p in ("yt-dlp/yt-dlp.exe", "yt-dlp/deno.exe", "ffmpeg/ffmpeg.exe",
                                                       "rvc/assets/uvr5_weights/HP5_only_main_vocal.pth")}
    return info


def _voices_listing(root: Path) -> str:
    """聲音資料夾裡有哪些檔案、多大（不放檔案本身）。"""
    lines = []
    vdir = root / "voices"
    if not vdir.is_dir():
        return "（沒有 voices 資料夾）\n"
    for d in sorted(vdir.iterdir()):
        if not d.is_dir():
            lines.append(f"{d.name}  {d.stat().st_size} bytes")
            continue
        lines.append(f"{d.name}/")
        for f in sorted(d.rglob("*")):
            if f.is_file():
                lines.append(f"    {f.relative_to(d)}  {f.stat().st_size} bytes")
    return "\n".join(lines) + "\n"


def make_report(root: str | Path = ".", state: dict | None = None, *, out_dir: str | Path | None = None,
                nvidia_smi: bool = True) -> Path:
    """打包成 data/reports/問題回報-<日期時間>.zip，回傳路徑。state = Controller.snapshot()（程式出錯時沒有）。"""
    root = Path(root)
    out = Path(out_dir) if out_dir else root / "data" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{PREFIX}{time.strftime('%Y%m%d-%H%M%S')}.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("說明.txt", "變聲裊器的問題回報：紀錄、設定、電腦資訊。沒有聲音檔和模型。\n"
                              "看的人先讀 疑難排解-給AI看.md，再對照 logs 和 info.json。\n")
        info = system_info(root)
        if state is not None:
            info["state"] = state
        z.writestr("info.json", json.dumps(info, ensure_ascii=False, indent=2, default=str))
        for name in LOG_FILES:
            p = root / "logs" / name
            if p.is_file():
                try:
                    z.writestr(f"logs/{name}", _tail(p))
                except OSError as e:
                    z.writestr(f"logs/{name}.error.txt", str(e))
        for rel in ("config.yaml", "data/prefs.json", "data/overrides.json"):
            p = root / rel
            if p.is_file():
                z.write(p, rel)
        z.writestr("voices.txt", _voices_listing(root))
        if nvidia_smi:
            exe = shutil.which("nvidia-smi") or r"C:\Windows\System32\nvidia-smi.exe"
            z.writestr("nvidia-smi.txt", _run([exe]) if Path(exe).is_file() or shutil.which("nvidia-smi")
                       else "找不到 nvidia-smi（沒有 NVIDIA 顯示卡，或沒裝驅動）")
    _prune(out)
    return path


def _prune(out: Path):
    old = sorted(out.glob(f"{PREFIX}*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)[KEEP:]
    for p in old:
        p.unlink(missing_ok=True)


def reveal(path: Path):
    """打開檔案總管、選好這個檔案（使用者直接拖到 Discord／LINE 就好）。"""
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", str(Path(path).resolve())])  # noqa: S603,S607


def crash_report(root: Path) -> Path | None:
    """程式出錯關掉時用：打包失敗也不能再丟例外。"""
    try:
        return make_report(root)
    except Exception:  # noqa: BLE001
        try:
            traceback.print_exc()
        except Exception:  # noqa: BLE001 — pythonw 還沒轉向紀錄檔時 stderr 是 None
            pass
        return None
