"""M1 離線測試：wav → Whisper → (LLM 整理句子) → GPT-SoVITS → 輸出 wav。不需要麥克風和 VB-Cable。

範例：
    python scripts/offline_test.py --in my_voice.wav --out out.wav
    python scripts/offline_test.py --text "今天晚上要不要打牌" --out out.wav   # 跳過 STT
    python scripts/offline_test.py --in my_voice.wav --voice xiaoming --rewrite
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

import numpy as np
import soundfile as sf
from opencc import OpenCC

from app.config import Config
from app.player import resample
from app.tts_client import TTSClient
from app.voices import VoiceBank


def load_16k(path: str) -> np.ndarray:
    audio, sr = sf.read(path, dtype="float32", always_2d=True)
    return resample(audio.mean(axis=1), sr, 16000)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp")
    ap.add_argument("--text")
    ap.add_argument("--out", default="out.wav")
    ap.add_argument("--voice")
    ap.add_argument("--rewrite", action="store_true")
    ap.add_argument("-c", "--config", default="config.yaml")
    args = ap.parse_args()
    if not args.inp and not args.text:
        ap.error("要給 --in 或 --text 其中一個")

    cfg = Config.load(args.config)
    voices = VoiceBank(cfg.voices.dir, args.voice or cfg.voices.default)
    tts = TTSClient(cfg.tts)
    tts.set_voice(voices.current)

    text = args.text
    if args.inp:
        from app.stt import STT
        stt = STT(cfg.stt)
        stt.warmup()
        audio = load_16k(args.inp)
        t0 = time.perf_counter()
        text = stt.transcribe(audio)
        print(f"STT（{time.perf_counter() - t0:.2f}s，音檔 {len(audio) / 16000:.1f}s）：{text}")
        if not text:
            sys.exit("沒辨識到內容")

    if args.rewrite:
        from app.rewrite import Rewriter
        t0 = time.perf_counter()
        new = Rewriter(cfg.rewrite).rewrite(text, cfg.tts.text_lang)
        print(f"整理句子（{time.perf_counter() - t0:.2f}s）：{new}")
        text = new or text

    if cfg.tts.to_simplified:
        text = OpenCC("t2s").convert(text)

    t0 = time.perf_counter()
    first, parts, sr = None, [], 32000
    for sr, pcm in tts.stream(text):
        if first is None:
            first = time.perf_counter() - t0
        parts.append(pcm)
    total = time.perf_counter() - t0
    audio = np.concatenate(parts) if parts else np.zeros(0, np.float32)
    sf.write(args.out, audio, sr)
    print(f"TTS（{voices.current.name}）：首塊 {first or 0:.2f}s，全部 {total:.2f}s，"
          f"產出 {len(audio) / sr:.1f}s 音訊 @ {sr} Hz → {args.out}")


if __name__ == "__main__":
    main()
