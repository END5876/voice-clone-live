"""語音轉文字：faster-whisper + 幻覺過濾 + 統一轉台灣繁體。"""
from __future__ import annotations

from pathlib import Path

import numpy as np
from opencc import OpenCC

from .config import STTCfg
from .hallucination import HallucinationFilter, speech_units


def add_cuda_dll_dirs():
    """ctranslate2 自帶 cuDNN 但沒有 cuBLAS。從 pip 的 nvidia-cublas-cu12（打包版）或 torch（開發用 venv）找。"""
    import os
    import site
    import sys

    if sys.platform != "win32":
        return
    roots = [Path(p) for p in site.getsitepackages() + [site.getusersitepackages()]]
    for root in roots:
        for d in [*root.glob("nvidia/*/bin"), root / "torch" / "lib"]:
            if (d / "cublas64_12.dll").exists():
                os.add_dll_directory(str(d))
                os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
                return


class STT:
    def __init__(self, cfg: STTCfg):
        add_cuda_dll_dirs()
        from faster_whisper import WhisperModel

        self.cfg = cfg
        print(f"[STT] 載入 Whisper {cfg.model}（{cfg.device}/{cfg.compute_type}）…", flush=True)
        if not (Path(cfg.model_dir) / f"models--mobiuslabsgmbh--faster-whisper-{cfg.model}").exists():
            print("[STT] 第一次使用，下載模型中（約 1.6 GB）…", flush=True)
        self.model = WhisperModel(cfg.model, device=cfg.device, compute_type=cfg.compute_type,
                                  download_root=cfg.model_dir)
        self.to_tw = OpenCC("s2twp")
        self.filter = HallucinationFilter(cfg.hallucination_blacklist, cfg.initial_prompt)
        self.last_reject = ""       # 最近一次略過的原因，給介面顯示

    def speech_segments(self, audio: np.ndarray) -> list[dict]:
        """faster-whisper 內建的 Silero VAD（ONNX，不需要 torch）找出有人聲的片段（取樣點位置）。"""
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        opts = VadOptions(threshold=self.cfg.speech_threshold, min_speech_duration_ms=150,
                          min_silence_duration_ms=300, speech_pad_ms=200)
        return get_speech_timestamps(audio, opts)

    def warmup(self):
        # transcribe() 是惰性產生器，要取出結果才真的會跑（第一次跑會初始化 CUDA，約 1 秒）
        segs, _ = self.model.transcribe(np.zeros(16000, dtype=np.float32), language=self.cfg.language, beam_size=1)
        list(segs)

    def _reject(self, why: str) -> None:
        self.last_reject = why
        return None

    def transcribe(self, audio: np.ndarray) -> str | None:
        """有內容回傳文字；沒有就回傳 None，原因放在 self.last_reject。

        幻覺防線：① VAD 沒聽到人聲就不送 Whisper（最有效，靜音和雜音大多在這裡擋掉）
                  ② 只把有人聲的片段送進去  ③ 丟掉鬼打牆（壓縮比過高）的段落
                  ④ 刪掉已知的字幕雜訊句型  ⑤ 字數跟人聲長度對不起來就略過
        """
        self.last_reject = ""
        audio = np.asarray(audio, dtype=np.float32)
        if self.cfg.vad_filter:
            ts = self.speech_segments(audio)
            speech_s = sum(t["end"] - t["start"] for t in ts) / 16000
            if speech_s < self.cfg.min_speech_s:
                return self._reject("沒聽到人聲")
            audio = np.concatenate([audio[t["start"]:t["end"]] for t in ts])
        else:
            speech_s = len(audio) / 16000
        lang = self.cfg.language or None            # None = 自動偵測
        segments, info = self.model.transcribe(
            audio,
            language=lang,
            beam_size=self.cfg.beam_size,
            # 提示詞是中文，只在說中文時用；其他語言或自動偵測時會把結果硬拉成中文
            initial_prompt=self.cfg.initial_prompt if lang == "zh" else None,
            condition_on_previous_text=False,
            vad_filter=False,
        )
        kept = [
            s for s in segments
            if s.no_speech_prob < self.cfg.no_speech_prob_max and s.avg_logprob > self.cfg.avg_logprob_min
            and s.compression_ratio <= self.cfg.compression_ratio_max     # 太高代表在重複同一句（鬼打牆）
        ]
        text = "".join(s.text for s in kept).strip()
        if not text:
            return self._reject("聽不出內容")
        text, why = self.filter.clean(text)
        if text is None:
            return self._reject(why)
        if speech_units(text) > self.cfg.max_units_per_s * speech_s + 3:
            return self._reject(f"人聲只有 {speech_s:.1f} 秒卻辨識出一大段，像是 Whisper 幻覺")
        if (lang or info.language) in ("zh", "yue"):
            text = self.to_tw.convert(text)          # 只有中文轉台灣繁體，日文漢字轉了會變錯字
        return text
