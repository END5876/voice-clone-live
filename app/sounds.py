"""音效板：轉換好的音檔存成一顆顆按鈕，按下去播到送給 Discord 的輸出。

data/sounds/
  sounds.json      [{id, name, voice, voice_key, pitch, src, seconds, created}]，照加入順序
  <id>.wav         16-bit 單聲道，存的時候已經把音量拉到差不多
  <id>.src.<副檔名> 使用者上傳的原始音檔：事後調整音高時拿它重新轉換
  *.del            刪掉的（同一次執行內可以復原；下次啟動清掉）

「存成音檔」產生的檔案（data/takes/）也用這個類別：index="takes.json"、normalize=False（照原本的音量給使用者下載）。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
import wave
from pathlib import Path

import numpy as np

TARGET_RMS = 0.1      # 約 −20 dBFS，跟正常講話差不多大聲
PEAK_MAX = 0.9
NAME_MAX = 40


def read_wav(path) -> tuple[int, np.ndarray]:
    """讀 16-bit wav，回傳 (取樣率, float32 單聲道)。"""
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError("只支援 16-bit wav")
        x = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768
        ch = w.getnchannels()
        sr = w.getframerate()
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return sr, x


def write_wav(path, sr: int, x: np.ndarray):
    pcm = (np.clip(x, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sr))
        w.writeframes(pcm.tobytes())


def normalize(x: np.ndarray) -> np.ndarray:
    """拉到 TARGET_RMS，但最大值不超過 PEAK_MAX（音效之間、跟講話之間才不會差太多）。"""
    peak = float(np.abs(x).max()) if len(x) else 0.0
    if peak < 1e-4:
        return x
    rms = float(np.sqrt(np.mean(x * x)))
    return (x * min(TARGET_RMS / max(rms, 1e-6), PEAK_MAX / peak)).astype(np.float32)


def clean_name(name: str) -> str:
    name = " ".join(str(name or "").split())[:NAME_MAX]
    if not name:
        raise ValueError("名字不能是空的")
    return name


class SoundBank:
    def __init__(self, root, *, index: str = "sounds.json", normalize: bool = True):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.index = index
        self.normalize = normalize
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[int, np.ndarray]] = {}
        self.deleted: dict[str, dict] = {}
        for pat in ("*.del", "_tmp-*"):            # 上次刪掉的（這次已經不能復原）、做到一半的暫存
            for f in self.root.glob(pat):
                f.unlink(missing_ok=True)
        self.items: list[dict] = []
        try:
            data = json.loads((self.root / index).read_text(encoding="utf-8"))
            self.items = [d for d in data if (self.root / f"{d['id']}.wav").is_file()]
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _save(self):
        tmp = self.root / f"{self.index}.tmp"
        tmp.write_text(json.dumps(self.items, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.root / self.index)

    def tmp_path(self, suffix: str = ".wav") -> Path:
        """這個資料夾裡的暫存檔名（下次啟動沒用完的會清掉）。"""
        return self.root / f"_tmp-{uuid.uuid4().hex[:8]}{suffix}"

    def _level(self, x: np.ndarray) -> np.ndarray:
        return normalize(x) if self.normalize else x

    def get(self, sid: str) -> dict:
        for d in self.items:
            if d["id"] == sid:
                return d
        raise KeyError("找不到這個音效，可能已經刪掉了")

    def path(self, sid: str) -> Path:
        self.get(sid)
        return self.root / f"{sid}.wav"

    def src_path(self, sid: str) -> Path | None:
        """原始音檔（調整音高要用）；舊版建的音效沒有留。"""
        src = self.get(sid).get("src")
        return self.root / src if src and (self.root / src).is_file() else None

    def summary(self) -> list[dict]:
        return [{**{k: v for k, v in d.items() if k != "src"}, "repitch": self.src_path(d["id"]) is not None}
                for d in self.items]

    def add(self, wav_path, name: str, voice: str = "", *, voice_key: str = "", pitch: int | None = None,
            src=None, **extra) -> dict:
        """加入一個音效。src = 原始音檔，會搬進音效板資料夾（之後調整音高時重新轉換用）。extra 原樣存進清單。"""
        sr, x = read_wav(wav_path)
        sid = uuid.uuid4().hex[:10]
        write_wav(self.root / f"{sid}.wav", sr, self._level(x))
        item = {"id": sid, "name": clean_name(name), "voice": voice, "voice_key": voice_key, "pitch": pitch,
                "seconds": round(len(x) / sr, 2), "created": round(time.time()), **extra}
        if src is not None and Path(src).is_file():
            ext = Path(src).suffix.lower()
            item["src"] = f"{sid}.src{ext if ext.isascii() and len(ext) <= 6 else ''}"
            Path(src).replace(self.root / item["src"])
        with self._lock:
            self.items.append(item)
            self._save()
        return item

    def replace_audio(self, sid: str, wav_path, pitch: int, *, voice: str | None = None,
                      voice_key: str | None = None) -> dict:
        """重新轉換後（調整音高、換聲音）：換掉聲音，名字與位置不變。"""
        sr, x = read_wav(wav_path)
        with self._lock:
            d = self.get(sid)
            tmp = self.root / f"{sid}.wav.tmp"
            write_wav(tmp, sr, self._level(x))
            tmp.replace(self.root / f"{sid}.wav")
            self._cache.pop(sid, None)
            d["pitch"], d["seconds"] = int(pitch), round(len(x) / sr, 2)
            if voice_key is not None:
                d["voice"], d["voice_key"] = voice or voice_key, voice_key
            self._save()
        return d

    def rename_voice(self, old_key: str, new_key: str, name: str) -> int:
        """聲音改名後，把記著舊名字的音效一起改（換聲音／音高時才找得到當初的聲音）。回傳改了幾個。"""
        n = 0
        with self._lock:
            for d in [*self.items, *self.deleted.values()]:
                if old_key and d.get("voice_key") == old_key:
                    d["voice_key"], d["voice"] = new_key, name
                    n += 1
            if n:
                self._save()
        return n

    def load(self, sid: str) -> tuple[int, np.ndarray]:
        path = self.path(sid)
        if sid not in self._cache:
            self._cache[sid] = read_wav(path)
        return self._cache[sid]

    def _files(self, d: dict) -> list[Path]:
        return [self.root / f"{d['id']}.wav"] + ([self.root / d["src"]] if d.get("src") else [])

    def rename(self, sid: str, name: str) -> dict:
        with self._lock:
            d = self.get(sid)
            d["name"] = clean_name(name)
            self._save()
        return d

    def remove(self, sid: str) -> dict:
        with self._lock:
            d = self.get(sid)
            pos = self.items.index(d)
            for f in self._files(d):
                f.replace(f.with_name(f.name + ".del"))
            self.items.remove(d)
            self._cache.pop(sid, None)
            self.deleted[sid] = {**d, "_pos": pos}
            self._save()
        return d

    def restore(self, sid: str) -> dict:
        with self._lock:
            d = self.deleted.pop(sid, None)
            if d is None or not (self.root / f"{sid}.wav.del").is_file():
                raise KeyError("找不到要復原的音效")
            for f in self._files(d):
                g = f.with_name(f.name + ".del")
                if g.is_file():
                    g.replace(f)
            pos = d.pop("_pos")
            self.items.insert(min(pos, len(self.items)), d)
            self._save()
        return d
