"""M3 延遲測量：用同一個 wav 跑 N 次，量 STT、TTS 首塊、TTS 全部的耗時。

範例：
    python scripts/bench_latency.py --in my_voice.wav -n 10
    python scripts/bench_latency.py --in my_voice.wav --streaming-mode 2 --min-chunk 24
"""
import argparse
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

from opencc import OpenCC

from app.config import Config
from app.stt import STT
from app.tts_client import TTSClient
from app.voices import VoiceBank
from offline_test import load_16k  # noqa: E402


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("-n", type=int, default=10)
    ap.add_argument("--voice")
    ap.add_argument("--streaming-mode", type=int)
    ap.add_argument("--min-chunk", type=int)
    ap.add_argument("-c", "--config", default="config.yaml")
    args = ap.parse_args()

    cfg = Config.load(args.config)
    if args.streaming_mode is not None:
        cfg.tts.streaming_mode = args.streaming_mode
    if args.min_chunk is not None:
        cfg.tts.min_chunk_length = args.min_chunk

    voices = VoiceBank(cfg.voices.dir, args.voice or cfg.voices.default)
    tts = TTSClient(cfg.tts)
    tts.set_voice(voices.current)
    stt = STT(cfg.stt)
    audio = load_16k(args.inp)
    t2s = OpenCC("t2s")

    print("暖機中…")
    stt.warmup()
    for _ in tts.stream("你好。"):
        pass

    rows = {"stt": [], "tts_first": [], "tts_total": [], "sum_first": []}
    for i in range(args.n):
        t0 = time.perf_counter()
        text = stt.transcribe(audio) or "測試"
        t_stt = time.perf_counter() - t0
        t1 = time.perf_counter()
        first = None
        for _ in tts.stream(t2s.convert(text)):
            if first is None:
                first = time.perf_counter() - t1
        total = time.perf_counter() - t1
        rows["stt"].append(t_stt)
        rows["tts_first"].append(first or total)
        rows["tts_total"].append(total)
        rows["sum_first"].append(t_stt + (first or total))
        print(f"#{i + 1:>2}  STT {t_stt:.2f}s  TTS首塊 {first or 0:.2f}s  TTS全部 {total:.2f}s  「{text}」")

    print(f"\n音檔 {len(audio) / 16000:.1f}s，streaming_mode={cfg.tts.streaming_mode}，"
          f"min_chunk_length={cfg.tts.min_chunk_length}")
    print(f"{'階段':<12}{'中位數':>8}{'P90':>8}")
    for k, label in [("stt", "STT"), ("tts_first", "TTS 首塊"), ("tts_total", "TTS 全部"),
                     ("sum_first", "放開→出聲*")]:
        print(f"{label:<12}{statistics.median(rows[k]):>7.2f}s{pct(rows[k], 90):>7.2f}s")
    print("* 不含 PTT/VAD 判定與播放緩衝（約再加 0.05–0.1s）")


if __name__ == "__main__":
    main()
