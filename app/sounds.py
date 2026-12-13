"""音效板：轉換好的音檔存成一顆顆按鈕，按下去播到送給 Discord 的輸出。

data/sounds/
  sounds.json      [{id, name, voice, voice_key, pitch, src, seconds, created, versions, cur}]，照加入順序；
                   不變聲的音效多一個 raw: true，沒有聲音和音高。
                   一個音效可以有好幾個聲音版本：versions = [{vid, voice, voice_key, pitch, raw, seconds}]，
                   cur = 現在選的版本；最上層的 voice / voice_key / pitch / raw / seconds 永遠等於現在選的那個。
                   只有一個版本的（含舊版存的）可以沒有 versions，當作 vid ""。
  <id>.wav         16-bit 單聲道，存的時候已經把響度調到跟講話一樣（loudness.TARGET_LUFS）；第一個版本（vid ""）
  <id>-<vid>.wav   之後加的版本
  <id>.src.<副檔名> 使用者上傳的原始音檔：事後調整音高時拿它重新轉換
  *.del            刪掉的（同一次執行內可以復原；下次啟動清掉）

「存成音檔」產生的檔案（data/takes/）也用這個類別：index="takes.json"、normalize=False（照原本的音量給使用者下載）。
"""
from __future__ import annotations

import json
import shutil
import threading
import time
import uuid
import wave
from pathlib import Path

import numpy as np

RAW_SR = 48000        # 不變聲的音效：解碼成這個取樣率
RAW_MAX_S = 20 * 60   # 一次最長 20 分鐘（跟 RVC 轉換一樣）
PEAK_MAX = 0.95       # 正規化後的最大值（軟限幅的上限）
NAME_MAX = 40
VER_KEYS = ("voice", "voice_key", "pitch", "raw", "seconds")   # 每個版本各自的欄位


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


def decode_audio(path, start: float | None = None, end: float | None = None) -> np.ndarray:
    """用 av（faster-whisper 帶的）解碼各種音檔／影片的聲音，回傳 RAW_SR 單聲道 float32，只取 start～end 秒。
    不經過變聲引擎。讀不了、沒有聲音、太長都丟 ValueError（訊息直接給使用者看）。"""
    import av
    start = max(0.0, float(start or 0))
    limit = start + RAW_MAX_S + 1            # 太長的不必整個解碼完
    stop = limit if end is None else min(float(end), limit)
    chunks, t0 = [], None
    try:
        with av.open(str(path)) as c:
            st = next((s for s in c.streams if s.type == "audio"), None)
            if st is None:
                raise ValueError("這個檔案裡沒有聲音")
            if start > 0:
                c.seek(int(start * 1_000_000))       # 微秒；往前跳到最近的影格
            rs = av.AudioResampler(format="flt", layout="mono", rate=RAW_SR)
            for f in c.decode(st):
                if f.time is not None and f.time > stop:
                    break
                if t0 is None:
                    t0 = f.time or 0.0
                chunks += [o.to_ndarray().reshape(-1) for o in rs.resample(f)]
            if chunks:
                chunks += [o.to_ndarray().reshape(-1) for o in rs.resample(None)]
    except av.error.FFmpegError as e:
        raise ValueError("讀不了這個檔案，換成 wav、mp3 或 m4a 再試") from e
    x = np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(0, np.float32)
    x = x[max(0, round((start - (t0 or 0.0)) * RAW_SR)):]
    x = x[:max(0, round((stop - start) * RAW_SR))]
    if start and not len(x):
        raise ValueError("開始時間超過檔案的長度了")
    if len(x) > RAW_MAX_S * RAW_SR:
        raise ValueError(f"檔案太長，一次最多 {RAW_MAX_S // 60} 分鐘，選短一點的範圍")
    if len(x) < 0.1 * RAW_SR or not np.abs(x).max() > 1e-4:
        raise ValueError("這一段沒有聲音，或太短")
    return x


def normalize(x: np.ndarray, sr: int) -> np.ndarray:
    """調到跟講話一樣的響度（loudness.TARGET_LUFS）：只算有聲音的部分、照人耳的感覺加權，
    開頭結尾很安靜、低音很重的音效才不會比別的大聲或小聲。"""
    from .loudness import level_clip

    return level_clip(x, sr)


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
        self._cache: dict[tuple[str, str], tuple[int, np.ndarray]] = {}   # (id, vid) → 聲音
        self.deleted: dict[str, dict] = {}
        self.deleted_versions: dict[tuple[str, str], tuple[dict, int]] = {}
        shutil.rmtree(self.root / "_draft", ignore_errors=True)   # 上次沒加入的草稿（controller 的新增音效）
        for pat in ("*.del", "_tmp-*"):            # 上次刪掉的（這次已經不能復原）、做到一半的暫存
            for f in self.root.glob(pat):
                f.unlink(missing_ok=True)
        self.items: list[dict] = []
        try:
            data = json.loads((self.root / index).read_text(encoding="utf-8"))
            self.items = [d for d in data if self._wav(d["id"], d.get("cur", "")).is_file()]
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _save(self):
        tmp = self.root / f"{self.index}.tmp"
        tmp.write_text(json.dumps(self.items, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.root / self.index)

    def tmp_path(self, suffix: str = ".wav") -> Path:
        """這個資料夾裡的暫存檔名（下次啟動沒用完的會清掉）。"""
        return self.root / f"_tmp-{uuid.uuid4().hex[:8]}{suffix}"

    def _level(self, sr: int, x: np.ndarray) -> np.ndarray:
        return normalize(x, sr) if self.normalize else x

    def _wav(self, sid: str, vid: str = "") -> Path:
        return self.root / (f"{sid}-{vid}.wav" if vid else f"{sid}.wav")

    @staticmethod
    def versions(d: dict) -> list[dict]:
        """這個音效的所有版本（不改 d；舊的只有一個版本的音效也會回傳一個）。"""
        if d.get("versions"):
            return d["versions"]
        return [{"vid": "", **{k: d[k] for k in VER_KEYS if k in d}}]

    def _vers(self, d: dict) -> list[dict]:
        """要改版本之前呼叫：沒有 versions 的補上（呼叫的人負責 _save）。"""
        if not d.get("versions"):
            d["versions"] = self.versions(d)
            d["cur"] = d["versions"][0]["vid"]
        return d["versions"]

    @staticmethod
    def _sync(d: dict):
        """最上層的欄位換成現在選的版本。"""
        v = next(x for x in d["versions"] if x["vid"] == d.get("cur", ""))
        for k in VER_KEYS:
            if k in v:
                d[k] = v[k]
            else:
                d.pop(k, None)

    def version(self, sid: str, vid: str | None = None) -> dict:
        d = self.get(sid)
        vid = d.get("cur", "") if vid is None else vid
        for v in self.versions(d):
            if v["vid"] == vid:
                return v
        raise KeyError("找不到這個聲音版本，可能已經刪掉了")

    def get(self, sid: str) -> dict:
        for d in self.items:
            if d["id"] == sid:
                return d
        raise KeyError("找不到這個音效，可能已經刪掉了")

    def path(self, sid: str, vid: str | None = None) -> Path:
        """現在選的版本（或指定的 vid）的音檔。"""
        return self._wav(sid, self.version(sid, vid)["vid"])

    def src_path(self, sid: str) -> Path | None:
        """原始音檔（調整音高要用）；舊版建的音效沒有留。"""
        src = self.get(sid).get("src")
        return self.root / src if src and (self.root / src).is_file() else None

    def summary(self) -> list[dict]:
        return [{**{k: v for k, v in d.items() if k != "src"}, "versions": self.versions(d), "cur": d.get("cur", ""),
                 "repitch": self.src_path(d["id"]) is not None}
                for d in self.items]

    def add(self, wav_path, name: str, voice: str = "", *, voice_key: str = "", pitch: int | None = None,
            src=None, **extra) -> dict:
        """加入一個音效。src = 原始音檔，會搬進音效板資料夾（之後調整音高時重新轉換用）。extra 原樣存進清單。"""
        sr, x = read_wav(wav_path)
        sid = uuid.uuid4().hex[:10]
        write_wav(self.root / f"{sid}.wav", sr, self._level(sr, x))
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

    def replace_audio(self, sid: str, wav_path, pitch: int | None, *, voice: str | None = None,
                      voice_key: str | None = None, vid: str | None = None, raw: bool = False) -> dict:
        """重新轉換後（調整音高、換聲音）：換掉某個版本（沒給＝現在選的）的聲音，名字與位置不變。
        raw = 換成不變聲的版本。"""
        sr, x = read_wav(wav_path)
        with self._lock:
            d = self.get(sid)
            vers = self._vers(d)
            v = next((v for v in vers if v["vid"] == (d.get("cur", "") if vid is None else vid)), None)
            if v is None:
                raise KeyError("找不到這個聲音版本，可能已經刪掉了")
            path = self._wav(sid, v["vid"])
            tmp = path.with_name(path.name + ".tmp")
            write_wav(tmp, sr, self._level(sr, x))
            tmp.replace(path)
            self._cache.pop((sid, v["vid"]), None)
            v["seconds"] = round(len(x) / sr, 2)
            if raw:
                v.update(voice="", voice_key="", pitch=None, raw=True)
            else:
                v["pitch"] = int(pitch) if pitch is not None else v.get("pitch")
                if voice_key is not None:
                    v["voice"], v["voice_key"] = voice or voice_key, voice_key
                    v.pop("raw", None)           # 本來不變聲的，現在變成某個聲音了
            self._sync(d)
            self._save()
        return d

    def add_version(self, sid: str, wav_path, voice: str = "", *, voice_key: str = "", pitch: int | None = None,
                    raw: bool = False, select: bool = True) -> dict:
        """同一段音效多一個聲音版本（不動原本的版本）。回傳新版本。"""
        sr, x = read_wav(wav_path)
        with self._lock:
            d = self.get(sid)
            vers = self._vers(d)
            vid = uuid.uuid4().hex[:6]
            write_wav(self._wav(sid, vid), sr, self._level(sr, x))
            v = {"vid": vid, "voice": voice, "voice_key": voice_key, "pitch": pitch, "seconds": round(len(x) / sr, 2)}
            if raw:
                v.update(voice="", voice_key="", pitch=None, raw=True)
            vers.append(v)
            if select:
                d["cur"] = vid
            self._sync(d)
            self._save()
        return v

    def select_version(self, sid: str, vid: str) -> dict:
        with self._lock:
            d = self.get(sid)
            if not any(v["vid"] == vid for v in self.versions(d)):
                raise KeyError("找不到這個聲音版本，可能已經刪掉了")
            if vid != d.get("cur", ""):
                self._vers(d)
                d["cur"] = vid
                self._sync(d)
                self._save()
        return d

    def remove_version(self, sid: str, vid: str) -> dict:
        """刪掉一個版本（至少要留一個；要全刪就刪整個音效）。同一次執行內可以 restore_version。"""
        with self._lock:
            d = self.get(sid)
            vers = self._vers(d)
            v = next((v for v in vers if v["vid"] == vid), None)
            if v is None:
                raise KeyError("找不到這個聲音版本，可能已經刪掉了")
            if len(vers) == 1:
                raise ValueError("只剩這個版本，要刪的話刪整個音效")
            pos = vers.index(v)
            f = self._wav(sid, vid)
            f.replace(f.with_name(f.name + ".del"))
            vers.remove(v)
            self._cache.pop((sid, vid), None)
            if d.get("cur", "") == vid:
                d["cur"] = vers[min(pos, len(vers) - 1)]["vid"]
            self._sync(d)
            self.deleted_versions[(sid, vid)] = (v, pos)
            self._save()
        return v

    def restore_version(self, sid: str, vid: str) -> dict:
        with self._lock:
            d = self.get(sid)
            got = self.deleted_versions.pop((sid, vid), None)
            f = self._wav(sid, vid)
            g = f.with_name(f.name + ".del")
            if got is None or not g.is_file():
                raise KeyError("找不到要復原的聲音版本")
            v, pos = got
            g.replace(f)
            vers = self._vers(d)
            vers.insert(min(pos, len(vers)), v)
            d["cur"] = vid
            self._sync(d)
            self._save()
        return v

    def rename_voice(self, old_key: str, new_key: str, name: str) -> int:
        """聲音改名後，把記著舊名字的音效一起改（換聲音／音高時才找得到當初的聲音）。回傳改了幾個。"""
        n = 0
        with self._lock:
            for d in [*self.items, *self.deleted.values()]:
                hit = False
                for v in [d, *d.get("versions", ())]:
                    if old_key and v.get("voice_key") == old_key:
                        v["voice_key"], v["voice"] = new_key, name
                        hit = True
                n += hit
            if n:
                self._save()
        return n

    def load(self, sid: str) -> tuple[int, np.ndarray]:
        """現在選的版本的聲音。"""
        vid = self.version(sid)["vid"]
        key = (sid, vid)
        if key not in self._cache:
            sr, x = read_wav(self._wav(sid, vid))
            # 舊版存的音效是用別的方法調音量的，播之前用現在這套再調一次（已經調好的幾乎不會變）
            self._cache[key] = (sr, self._level(sr, x))
        return self._cache[key]

    def _files(self, d: dict) -> list[Path]:
        return ([self._wav(d["id"], v["vid"]) for v in self.versions(d)]
                + ([self.root / d["src"]] if d.get("src") else []))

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
            for k in [k for k in self._cache if k[0] == sid]:
                self._cache.pop(k)
            self.deleted[sid] = {**d, "_pos": pos}
            self._save()
        return d

    def restore(self, sid: str) -> dict:
        with self._lock:
            d = self.deleted.pop(sid, None)
            if d is None or not self._wav(sid, d.get("cur", "")).with_suffix(".wav.del").is_file():
                raise KeyError("找不到要復原的音效")
            for f in self._files(d):
                g = f.with_name(f.name + ".del")
                if g.is_file():
                    g.replace(f)
            pos = d.pop("_pos")
            self.items.insert(min(pos, len(self.items)), d)
            self._save()
        return d
