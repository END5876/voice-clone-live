"""量測顯存、記憶體、處理器、推論時間（開發用，不會播放任何聲音）。

另外開在 9881 / 9891，不碰使用者開著的 9880 / 9890。用來比較換引擎套件前後的差別：

    .venv\\Scripts\\python -X utf8 scripts\\dev\\measure_resources.py --voice <聲音>          :: 全部（變聲、語音克隆、Whisper）
    .venv\\Scripts\\python -X utf8 scripts\\dev\\measure_resources.py --voice <聲音> --only rvc :: 只有即時變聲（含音效板轉換 60 秒）
    .venv\\Scripts\\python -X utf8 scripts\\dev\\measure_resources.py --voice <聲音> --rvc-dir engines-cu128\\rvc --gsv-dir engines-cu128\\gpt-sovits

顯存是整張卡用量的差（nvidia-smi），所以量的時候不要開遊戲或其他吃顯卡的程式。
基準（2026-12-04，RTX 4070 Super、torch 2.0.0+cu118、一個女聲聲音）：
  即時變聲 0.86 GB、每塊推論 63–87 ms、CPU 約 1.5 核心；音效板轉換 60 秒最高 3.2 GB、1.5–2.5 秒（去背景聲 3.7–3.9 秒）
  語音克隆 2.9 GB；Whisper（float16）2.3 GB；三個都載入 6.2 GB
"""
import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402
from scipy.signal import resample_poly  # noqa: E402

from app import engines as E  # noqa: E402
from app.config import Config  # noqa: E402
from app.rvc_client import RVCClient  # noqa: E402
from app.voices import VoiceBank  # noqa: E402


def vram() -> int:
    out = subprocess.check_output(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"], text=True)
    return int(out.split()[0])


def tree(pid: int) -> tuple[int, int, float]:
    """行程樹的（工作集 MB、認可 MB、累計處理器秒數）。"""
    ps = ("$all=Get-CimInstance Win32_Process; $ids=@(%d); $i=0; while($i -lt $ids.Count){ $p=$ids[$i]; "
          "$all | ? { $_.ParentProcessId -eq $p } | ForEach-Object { $ids += $_.ProcessId }; $i++ }; "
          "$s=$all | ? { $ids -contains $_.ProcessId }; "
          "'{0} {1} {2}' -f (($s|Measure-Object WorkingSetSize -Sum).Sum/1MB), (($s|Measure-Object PrivatePageCount -Sum).Sum/1MB), "
          "((Get-Process -Id $ids -EA SilentlyContinue | ForEach-Object { $_.TotalProcessorTime.TotalSeconds } | Measure-Object -Sum).Sum)") % pid
    ws, priv, cpu = subprocess.check_output(["powershell", "-NoProfile", "-Command", ps], text=True).split()
    return round(float(ws)), round(float(priv)), float(cpu)


class Peak:
    """背景每 0.15 秒看一次顯存，記最高值。"""

    def __init__(self):
        self.peak, self.on = 0, True
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while self.on:
            self.peak = max(self.peak, vram())
            time.sleep(0.15)

    def reset(self):
        self.peak = vram()


def load16(path) -> np.ndarray:
    y, r = sf.read(str(path), dtype="float32")
    y = y if y.ndim == 1 else y.mean(1)
    return resample_poly(y, 16000, r).astype(np.float32)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", required=True)
    ap.add_argument("--only", choices=["all", "rvc"], default="all")
    ap.add_argument("--rvc-dir", help="要測的 RVC 引擎資料夾（預設照 config.yaml）")
    ap.add_argument("--gsv-dir", help="要測的 GPT-SoVITS 引擎資料夾（預設照 config.yaml）")
    ap.add_argument("--compute-type", help="Whisper 的 compute_type（預設照 config.yaml）")
    a = ap.parse_args()

    cfg = Config.load("config.yaml")
    cfg.rvc.port, cfg.tts.base_url = 9891, "http://127.0.0.1:9881"
    if a.rvc_dir:
        cfg.engines.rvc_dir = a.rvc_dir
    if a.gsv_dir:
        cfg.engines.gpt_sovits_dir = a.gsv_dir
    if a.compute_type:
        cfg.stt.compute_type = a.compute_type
    for port in (9881, 9891):
        if E.port_open("127.0.0.1", port):
            sys.exit(f"{port} 已經有人在用，先關掉")
    eng = E.build_engines(cfg)
    bank = VoiceBank("voices")
    voice = bank.voices[a.voice]
    res, stats = {"voice": a.voice, "baseline_vram_mb": vram()}, []
    base = res["baseline_vram_mb"]
    pk = Peak()
    try:
        # ---- 即時變聲 ----
        t = time.monotonic()
        eng["rvc"].start()
        eng["rvc"].wait_ready(240)
        res["rvc_start_s"] = round(time.monotonic() - t, 1)
        rvc = RVCClient(cfg.rvc, on_audio=lambda sr, x: None,
                        on_event=lambda e: stats.append(e["infer_ms"]) if e.get("type") == "rvc_stats" else None)
        rvc.connect()
        t = time.monotonic()
        rvc.load(voice, out_sr=48000)
        res["rvc_load_voice_s"] = round(time.monotonic() - t, 1)
        speech = np.concatenate([load16(p) for p in sorted(Path("voices").glob("*/ref.wav"))])[:16000 * 30]
        pk.reset()
        c0, t0 = tree(eng["rvc"].proc.pid)[2], time.monotonic()
        for i in range(0, len(speech), 512):          # 照即時的速度送 30 秒真人講話
            rvc.feed(speech[i:i + 512])
            time.sleep(max(0, t0 + (i + 512) / 16000 - time.monotonic()))
        time.sleep(1)
        ws, priv, c1 = tree(eng["rvc"].proc.pid)
        res["rvc_live"] = {"vram_mb": vram() - base, "vram_peak_mb": pk.peak - base, "ram_mb": ws, "commit_mb": priv,
                           "cpu_cores": round((c1 - c0) / (time.monotonic() - t0), 2),
                           "infer_ms_avg": round(float(np.mean(stats)), 1) if stats else None,
                           "infer_ms_max": round(float(np.max(stats)), 1) if stats else None}
        tmp = ROOT / "data" / "measure-tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        src = tmp / "clip60.wav"
        sf.write(src, np.tile(speech, 2)[:16000 * 60], 16000)
        for uvr in (False, True):                      # 音效板：60 秒，不去／去背景聲
            pk.reset()
            t = time.monotonic()
            rvc.convert(src, tmp / "out60.wav", start=0.0, end=60.0, uvr=uvr)
            res[f"convert60{'_uvr' if uvr else ''}"] = {"s": round(time.monotonic() - t, 1),
                                                         "vram_peak_mb": pk.peak - base, "vram_after_mb": vram() - base}
        rvc.close()
        v_rvc = vram()
        if a.only == "all":
            # ---- 語音克隆 ----
            from app.tts_client import TTSClient
            t = time.monotonic()
            eng["gsv"].start()
            eng["gsv"].wait_ready(240)
            res["gsv_start_s"] = round(time.monotonic() - t, 1)
            tts = TTSClient(cfg.tts)
            tts.set_voice(voice)
            t = time.monotonic()
            sr, pcm = tts.synth("今天天氣很好，我們一起去公園散步吧。")
            ws, priv, _ = tree(eng["gsv"].proc.pid)
            res["gsv"] = {"first_sentence_s": round(time.monotonic() - t, 1), "audio_s": round(len(pcm) / sr, 1),
                          "vram_mb": vram() - v_rvc, "ram_mb": ws, "commit_mb": priv}
            v_gsv = vram()
            # ---- Whisper（在這個行程裡）----
            from app.stt import add_cuda_dll_dirs
            add_cuda_dll_dirs()
            from faster_whisper import WhisperModel
            t = time.monotonic()
            m = WhisperModel(cfg.stt.model, device="cuda", compute_type=cfg.stt.compute_type,
                             download_root="models/whisper")
            list(m.transcribe(speech[:16000 * 5], language="zh", beam_size=1)[0])
            res["whisper"] = {"compute_type": cfg.stt.compute_type, "load_s": round(time.monotonic() - t, 1),
                              "vram_mb": vram() - v_gsv}
        res["total_vram_mb"] = vram() - base
    finally:
        pk.on = False
        for e in eng.values():
            if e.proc and e.proc.poll() is None:
                e.proc.kill()
        import shutil
        shutil.rmtree(ROOT / "data" / "measure-tmp", ignore_errors=True)
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
