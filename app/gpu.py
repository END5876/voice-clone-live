"""顯示卡檢查：用 nvidia-smi 查名稱、驅動版本、運算能力（不 import torch，主程式的 torch 是 CPU 版）。

- 驅動太舊：附的引擎是 CUDA 12.8 版 torch 時，驅動要 570.65 以上（CUDA 12.8 的要求），不然引擎可能開不起來
- GTX 16 系列不能用半精度：語音克隆的 tts_infer.yaml 改成 is_half: false（判斷方式照 GPT-SoVITS 自己的 config.py）；
  變聲引擎的 RVC 會自己依顯示卡名稱改全精度
- 只支援 GTX 16、RTX 30／40／50（運算能力 7.5 以上）
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

# 引擎裡的 torch 是哪一版 CUDA → Windows 驅動至少要多少（NVIDIA 各版 CUDA 說明的 Toolkit Driver Version）
DRIVER_MIN = {"11.8": "452.39", "12.8": "570.65"}
DRIVER_URL = "https://www.nvidia.com/zh-tw/drivers/"
MIN_CC = 7.5    # GTX 16（Turing）


def _ver(s: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", s or ""))


def query(run=subprocess.run) -> dict | None:
    """第一張 NVIDIA 顯示卡的 {name, driver, cc}；沒有顯示卡或沒裝驅動回傳 None。cc 是 7.5 這種數字，查不到是 None。"""
    exe = shutil.which("nvidia-smi") or r"C:\Windows\System32\nvidia-smi.exe"
    for fields in ("name,driver_version,compute_cap", "name,driver_version"):   # 很舊的驅動不認得 compute_cap
        try:
            r = run([exe, f"--query-gpu={fields}", "--format=csv,noheader"], capture_output=True, text=True,
                    timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            return None
        line = (r.stdout or "").strip().splitlines()[:1]
        if r.returncode != 0 or not line:
            continue
        parts = [p.strip() for p in line[0].split(",")]
        cc = None
        if len(parts) > 2:
            try:
                cc = float(parts[2])
            except ValueError:
                pass
        return {"name": parts[0], "driver": parts[1] if len(parts) > 1 else "", "cc": cc}
    return None


def engine_cuda(*folders: Path) -> str | None:
    """引擎 runtime 裡 torch 的 CUDA 版本（讀 torch/version.py，不 import）；有好幾個取最新的。"""
    found = []
    for f in folders:
        p = Path(f) / "runtime" / "Lib" / "site-packages" / "torch" / "version.py"
        try:
            m = re.search(r"^cuda\s*(?::[^=\n]*)?=\s*['\"]([\d.]+)['\"]", p.read_text(encoding="utf-8"), re.M)
        except OSError:
            continue
        if m:
            found.append(m.group(1))
    return max(found, key=_ver) if found else None


def needs_fp32(gpu: dict | None) -> bool:
    """GTX 16 系列（名稱有 16xx、運算能力 7.5）用半精度會出錯或變慢，要全精度。"""
    if not gpu:
        return False
    return bool(re.search(r"16\d{2}", gpu.get("name", ""))) and gpu.get("cc") in (None, 7.5)


def check(gpu: dict | None, cuda: str | None) -> dict:
    """給介面的結果：problem 是 ""（沒問題）／no_gpu／old_driver／old_gpu，text 是給使用者看的說明。"""
    out = {"name": "", "driver": "", "cc": None, "cuda": cuda, "fp16": True, "problem": "", "text": "",
           "need": "", "url": DRIVER_URL}
    if gpu is None:
        out.update(problem="no_gpu", fp16=False,
                   text="找不到 NVIDIA 顯示卡，或還沒裝顯示卡驅動。這個程式要用 NVIDIA 的 GTX 16、RTX 30／40／50 系列顯示卡；"
                        "有的話到 NVIDIA 官網下載安裝最新的驅動，裝好後把這個程式關掉再開")
        return out
    out.update(name=gpu.get("name", ""), driver=gpu.get("driver", ""), cc=gpu.get("cc"), fp16=not needs_fp32(gpu))
    need = DRIVER_MIN.get(cuda or "")
    if need is None and cuda and _ver(cuda) >= (12, 8):
        need = DRIVER_MIN["12.8"]
    if gpu.get("cc") is not None and gpu["cc"] < MIN_CC:
        out.update(problem="old_gpu",
                   text=f"這張顯示卡（{out['name']}）比較舊，不在支援範圍內（GTX 16、RTX 30／40／50 系列），可能沒辦法用")
    elif need and _ver(out["driver"]) < _ver(need):
        out.update(problem="old_driver", need=need,
                   text=f"顯示卡驅動太舊（現在是 {out['driver']}，要 {need} 以上），變聲和語音克隆可能開不起來。"
                        "到 NVIDIA 官網下載安裝最新的驅動，裝好後把這個程式關掉再開")
    return out
