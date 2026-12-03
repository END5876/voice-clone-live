"""GPT-SoVITS api_v2 用戶端：串流 POST /tts，邊收邊吐出 (取樣率, float32 PCM)。"""
from __future__ import annotations

import struct
import threading
from typing import Iterator

import httpx
import numpy as np

from .config import TTSCfg


class WavStreamParser:
    """吃進任意切割的 wav 位元組，吐出 float32 PCM。

    GPT-SoVITS 串流時只有第一個區塊帶 wav 檔頭，檔頭裡的長度欄位不可靠，
    所以這裡只讀 fmt 區塊拿格式，找到 data 區塊後其餘全部當 PCM。
    """

    def __init__(self):
        self._buf = b""
        self.sample_rate: int | None = None
        self.channels = 1
        self.bits = 16
        self._in_data = False

    def feed(self, data: bytes) -> np.ndarray | None:
        self._buf += data
        if not self._in_data and not self._parse_header():
            return None
        width = self.bits // 8 * self.channels
        n = len(self._buf) // width * width
        if n == 0:
            return None
        raw, self._buf = self._buf[:n], self._buf[n:]
        if self.bits == 16:
            pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        elif self.bits == 32:
            pcm = np.frombuffer(raw, dtype="<f4").astype(np.float32)
        else:
            raise ValueError(f"不支援 {self.bits}-bit wav")
        if self.channels > 1:
            pcm = pcm.reshape(-1, self.channels).mean(axis=1)
        return pcm

    def _parse_header(self) -> bool:
        b = self._buf
        if len(b) < 12:
            return False
        if b[:4] != b"RIFF" or b[8:12] != b"WAVE":
            raise ValueError("TTS 回傳的不是 wav，請確認 media_type=wav")
        pos = 12
        while pos + 8 <= len(b):
            cid = b[pos:pos + 4]
            size = struct.unpack_from("<I", b, pos + 4)[0]
            if cid == b"fmt ":
                if pos + 8 + 16 > len(b):
                    return False
                _fmt, ch, sr, _br, _ba, bits = struct.unpack_from("<HHIIHH", b, pos + 8)
                self.channels, self.sample_rate, self.bits = ch, sr, bits
            elif cid == b"data":
                if self.sample_rate is None:
                    raise ValueError("wav 缺少 fmt 區塊")
                self._buf = b[pos + 8:]
                self._in_data = True
                return True
            pos += 8 + size + (size & 1)
        return False


class TTSClient:
    def __init__(self, cfg: TTSCfg):
        self.cfg = cfg
        self.http = httpx.Client(base_url=cfg.base_url, timeout=httpx.Timeout(30.0, read=60.0))
        self.voice = None
        self._loaded_weights: tuple[str | None, str | None] = (None, None)

    # ---------- 聲音切換 ----------
    def set_voice(self, voice):
        # 各聲音的權重用絕對路徑（API 的工作目錄不在這裡）；底模路徑照設定檔，相對於 GPT-SoVITS 資料夾
        gpt = str(voice.gpt_path.resolve()) if voice.gpt_path else self.cfg.base_gpt_weights
        sovits = str(voice.sovits_path.resolve()) if voice.sovits_path else self.cfg.base_sovits_weights
        cur_gpt, cur_sovits = self._loaded_weights
        if gpt and gpt != cur_gpt:
            self._load_weights("/set_gpt_weights", gpt, voice)
        if sovits and sovits != cur_sovits:
            self._load_weights("/set_sovits_weights", sovits, voice)
        self._loaded_weights = (gpt or cur_gpt, sovits or cur_sovits)
        self.voice = voice

    def forget_weights(self):
        """聲音的模型檔被換掉時呼叫：下次 set_voice 即使路徑一樣也重新載入。"""
        self._loaded_weights = (None, None)

    def _load_weights(self, endpoint: str, path: str, voice):
        r = self.http.get(endpoint, params={"weights_path": path})
        if r.status_code >= 400:
            try:
                why = r.json().get("Exception") or r.json().get("message") or r.text
            except ValueError:
                why = r.text
            raise RuntimeError(f"GPT-SoVITS 載入 {voice.name} 的權重失敗：{why}（檔案：{path}）")

    # ---------- 合成 ----------
    def build_request(self, text: str, streaming_mode: int | None = None) -> dict:
        """streaming_mode：None 照設定；0 = 不串流（整段合成完才回傳，品質最好）。"""
        v = self.voice
        mode = self.cfg.streaming_mode if streaming_mode is None else int(streaming_mode)
        body = {
            "text": text,
            "text_lang": self.cfg.text_lang,
            "ref_audio_path": str(v.ref_wav.resolve()),   # 絕對路徑：API 的工作目錄不在這裡
            "prompt_text": v.ref_text,
            "prompt_lang": v.prompt_lang,
            "text_split_method": self.cfg.text_split_method,
            "media_type": "wav",
            "streaming_mode": mode,
            "speed_factor": self.cfg.speed_factor,
            "top_k": self.cfg.top_k,
            "temperature": self.cfg.temperature,
        }
        if mode:
            body["min_chunk_length"] = self.cfg.min_chunk_length
            body["overlap_length"] = self.cfg.overlap_length
        if v.aux_refs:
            body["aux_ref_audio_paths"] = [str(p.resolve()) for p in v.aux_refs]
        return body

    def stream(self, text: str, cancel: threading.Event | None = None,
               streaming_mode: int | None = None) -> Iterator[tuple[int, np.ndarray]]:
        if self.voice is None:
            raise RuntimeError("還沒選聲音")
        parser = WavStreamParser()
        with self.http.stream("POST", "/tts", json=self.build_request(text, streaming_mode)) as r:
            if r.status_code != 200:
                r.read()
                raise RuntimeError(f"GPT-SoVITS 回傳 {r.status_code}：{r.text[:300]}")
            for chunk in r.iter_bytes():
                if cancel is not None and cancel.is_set():
                    return
                pcm = parser.feed(chunk)
                if pcm is not None and len(pcm):
                    yield parser.sample_rate, pcm

    def synth(self, text: str, cancel: threading.Event | None = None,
              streaming_mode: int | None = None) -> tuple[int, np.ndarray]:
        """一次拿完整段音訊（暖機、「存成音檔」用；存成音檔時 streaming_mode=0 不串流）。"""
        sr, parts = 32000, []
        for sr, pcm in self.stream(text, cancel, streaming_mode):
            parts.append(pcm)
        return sr, (np.concatenate(parts) if parts else np.zeros(0, np.float32))

    def ping(self) -> bool:
        try:
            # api_v2 沒有健康檢查端點，打不存在的路徑拿到 404 也代表服務活著
            self.http.get("/", timeout=3)
            return True
        except httpx.HTTPError:
            return False
