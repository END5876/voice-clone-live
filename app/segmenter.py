"""斷句：把收音小塊組成一整句 Utterance。支援 PTT（按住說話）與 VAD（自動偵測）。"""
from __future__ import annotations

import collections
import itertools
import queue
import threading
import time
from dataclasses import dataclass, field

import numpy as np

from .audio_io import FRAME_SAMPLES
from .config import SegmenterCfg

_seq = itertools.count(1)


@dataclass
class Utterance:
    audio: np.ndarray                # 16 kHz mono float32
    t_start: float                   # perf_counter
    t_end: float                     # 放開 PTT / VAD 判定講完的時間
    seq: int = field(default_factory=lambda: next(_seq))
    timings: dict = field(default_factory=dict)
    out: object = None               # 不是 None 時播到這裡，不送主輸出（設定引導的「試一句」）
    on_done: object = None           # 合成完呼叫 on_done(ok, 錯誤訊息)
    save: object = None              # 「存成音檔」：不播放，整段合成完呼叫 save(sr, pcm, 文字, 聲音, seq)
    text: str = ""                   # 辨識（＋整理）後要唸的句子（顯示、存檔用；送 TTS 的可能轉成簡體）

    @property
    def duration(self) -> float:
        return len(self.audio) / 16000


class Segmenter:
    PRE_ROLL_S = 0.25  # 開始前多留一小段，避免吃掉第一個字

    def __init__(self, cfg: SegmenterCfg, frames: "queue.Queue[np.ndarray]",
                 out: "queue.Queue[Utterance]", on_utterance=None, sample_rate: int = 16000,
                 on_state=None, on_error=None):
        self.cfg = cfg
        self.frames = frames
        self.out = out
        self.on_utterance = on_utterance
        self.on_state = on_state or (lambda recording: None)   # 錄音開始/結束時通知介面
        self.on_error = on_error or (lambda msg: print(f"[斷句] {msg}", flush=True))
        self.sr = sample_rate
        self.frame_s = FRAME_SAMPLES / sample_rate
        self.paused = threading.Event()
        self.ui_pressed = threading.Event()   # 網頁上「按住說話」按鈕
        self._stop = threading.Event()
        self._vad = None
        self._keyboard = None
        self._started = False
        self.force_ptt = False    # 即時變聲的「存成音檔」：一律按著錄（不管啟動模式設成什麼）
        self.hotkeys_enabled = True   # 快捷鍵總開關（關掉時不讀按住說話鍵，介面上的按鈕照樣能用）
        self.max_s: float | None = None   # 不是 None 時取代 cfg.max_utterance_s（錄音可以比較長）

    @property
    def mode(self) -> str:
        return "ptt" if self.force_ptt else self.cfg.mode

    @mode.setter
    def mode(self, value: str):
        self.cfg.mode = value

    # ---------- 公用 ----------
    def start(self):
        if self._started:
            return
        self._started = True
        threading.Thread(target=self._run, name="segmenter", daemon=True).start()

    def _max_frames(self) -> int:
        return int((self.max_s or self.cfg.max_utterance_s) / self.frame_s)

    def stop(self):
        self._stop.set()

    def _emit(self, chunks: list[np.ndarray], t_start: float):
        if not chunks:
            return
        audio = np.concatenate(chunks)
        dur = len(audio) / self.sr
        if dur < self.cfg.min_utterance_s:
            return
        utt = Utterance(audio=audio, t_start=t_start, t_end=time.perf_counter())
        if self.on_utterance:
            self.on_utterance(utt)
        else:
            self.out.put(utt)

    def _run(self):
        # 模式可以在執行中切換：各自的迴圈發現模式變了就返回
        while not self._stop.is_set():
            try:
                if self.mode == "ptt":
                    self._run_ptt()
                else:
                    self._ensure_vad()
                    self._run_vad()
            except Exception as e:  # noqa: BLE001
                if self.mode == "vad":
                    self.mode = "ptt"
                    self.on_error(f"自動偵測（VAD）無法使用，已改回按住說話：{e.__class__.__name__}: {e}")
                else:
                    self.on_error(f"斷句發生錯誤：{e}")
                    time.sleep(0.5)

    def _key_pressed(self) -> bool:
        if self.ui_pressed.is_set():
            return True
        if not self.hotkeys_enabled:
            return False
        if self._keyboard is None:
            try:
                import keyboard  # 延後 import，測試環境不一定有
                self._keyboard = keyboard
            except ImportError:
                self._keyboard = False
        try:
            return bool(self._keyboard) and self._keyboard.is_pressed(self.cfg.ptt_key)
        except Exception:  # noqa: BLE001  鍵名打錯等狀況不要讓整個執行緒掛掉
            return False

    # ---------- PTT ----------
    def _run_ptt(self):
        pre = collections.deque(maxlen=max(1, int(self.PRE_ROLL_S / self.frame_s)))
        chunks: list[np.ndarray] = []
        recording = False
        t_start = 0.0
        while not self._stop.is_set() and self.mode == "ptt":
            try:
                frame = self.frames.get(timeout=0.1)
            except queue.Empty:
                frame = None
            pressed = self._key_pressed() and not self.paused.is_set()
            if pressed and not recording:
                recording, t_start = True, time.perf_counter()
                chunks = list(pre)
                self.on_state(True)
            if frame is None:
                if recording and not pressed:  # 放開時剛好沒有新音訊
                    recording = False
                    self.on_state(False)
                    self._emit(chunks, t_start)
                    chunks = []
                continue
            if recording:
                chunks.append(frame)
                if not pressed or len(chunks) >= self._max_frames():
                    recording = False
                    self.on_state(False)
                    self._emit(chunks, t_start)
                    chunks = []
            else:
                pre.append(frame)
        if recording:
            self.on_state(False)

    # ---------- VAD ----------
    def _ensure_vad(self):
        if self._vad is None:
            from silero_vad import load_silero_vad
            self._vad = load_silero_vad()

    def _speech_prob(self, frame: np.ndarray) -> float:
        import torch
        return float(self._vad(torch.from_numpy(frame), self.sr).item())

    def _run_vad(self):
        pre = collections.deque(maxlen=max(1, int(self.PRE_ROLL_S / self.frame_s)))
        chunks: list[np.ndarray] = []
        in_speech = False
        silence_frames = 0
        t_start = 0.0
        need_silence = max(1, int(self.cfg.vad_silence_ms / 1000 / self.frame_s))
        on_th, off_th = self.cfg.vad_threshold, max(0.05, self.cfg.vad_threshold - 0.15)
        while not self._stop.is_set() and self.mode == "vad":
            try:
                frame = self.frames.get(timeout=0.1)
            except queue.Empty:
                continue
            if self.paused.is_set():
                if in_speech:
                    self.on_state(False)
                in_speech, chunks = False, []
                pre.clear()
                continue
            need_silence = max(1, int(self.cfg.vad_silence_ms / 1000 / self.frame_s))  # 可在介面即時調整
            p = self._speech_prob(frame)
            if not in_speech:
                pre.append(frame)
                if p >= on_th:
                    in_speech, silence_frames = True, 0
                    t_start = time.perf_counter()
                    chunks = list(pre)
                    pre.clear()
                    self.on_state(True)
                continue
            chunks.append(frame)
            silence_frames = silence_frames + 1 if p < off_th else 0
            if silence_frames >= need_silence or len(chunks) >= self._max_frames():
                # 去掉尾巴的靜音再送出
                if silence_frames:
                    chunks = chunks[: len(chunks) - silence_frames + 2]
                in_speech = False
                self.on_state(False)
                self._emit(chunks, t_start)
                chunks = []
                self._vad.reset_states()
        if in_speech:
            self.on_state(False)
