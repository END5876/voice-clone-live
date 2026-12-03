"""假的 yt-dlp：照網址決定行為，輸出格式跟 app/ytdl.py 要求 yt-dlp 印的一樣（META / PROG / FILE）。

    python fake_ytdlp.py -P <資料夾> -- <網址>
"""
import sys
import time
import wave
from pathlib import Path

import numpy as np


def main():
    args = sys.argv[1:]
    work = Path(args[args.index("-P") + 1])
    url = args[args.index("--") + 1]
    host = url.split("/")[2]
    if host == "private":
        print("ERROR: [youtube] abc: Private video. Sign in if you've been granted access to this video", flush=True)
        return 1
    if host == "weird":
        print("WARNING: something", flush=True)
        print("ERROR: [generic] Something weird happened", flush=True)
        return 1
    if host == "long":
        print("META 99999|False|很長的影片", flush=True)
        time.sleep(30)
        return 0
    if host == "live":
        print("META NA|True|直播", flush=True)
        time.sleep(30)
        return 0
    song = host == "song"              # 介面測試用：20 秒、音量有起伏（波形看得出形狀），下載慢一點看得到進度
    seconds = 20 if song else 2
    print(f"META {seconds:.1f}|False|" + ("一首歌" if song else "測試影片 v1.2"), flush=True)
    for p in ("  0.0%", " 50.0%", "100.0%"):
        print(f"PROG {p}", flush=True)
        if song:
            time.sleep(0.6)
    t = np.arange(seconds * 16000) / 16000
    env = (0.2 + 0.8 * np.abs(np.sin(2 * np.pi * t / 5))) if song else 1.0
    pcm = (0.4 * env * np.sin(2 * np.pi * 220 * t) * 32767).astype("<i2")
    work.mkdir(parents=True, exist_ok=True)
    out = work / ("input.wav" if song else "input.webm")   # 假的 decode 只看內容（wav），不看副檔名
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
        w.writeframes(pcm.tobytes())
    print(f"FILE {out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
