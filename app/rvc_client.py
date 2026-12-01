"""RVC 橋接伺服器的用戶端：把 16 kHz 麥克風小塊湊成區塊送出，收到的變聲音訊交給播放器。"""
from __future__ import annotations

import collections
import itertools
import socket
import sys
import threading
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "rvc_bridge"))
from protocol import AUDIO, JSON, decode_audio, decode_json, recv_frame, send_audio, send_json  # noqa: E402

from .config import RVCCfg  # noqa: E402


class RVCError(RuntimeError):
    pass


class RVCClient:
    def __init__(self, cfg: RVCCfg, on_audio, on_event=None):
        self.cfg = cfg
        self.on_audio = on_audio          # (sr, pcm) -> None
        self.on_event = on_event or (lambda ev: None)
        self.sock: socket.socket | None = None
        self.ready = False
        self.info: dict = {}
        self._ids = itertools.count(1)
        self._pending: dict[int, list] = {}
        self._send_lock = threading.Lock()
        self._acc: list[np.ndarray] = []
        self._acc_len = 0
        self._sent_at: collections.deque[float] = collections.deque()
        self.rtt_ms = 0.0
        self.loaded_key: str | None = None

    # ---------- 連線 ----------
    @property
    def connected(self) -> bool:
        return self.sock is not None

    def connect(self, timeout: float = 3.0):
        if self.sock:
            return
        try:
            s = socket.create_connection((self.cfg.host, self.cfg.port), timeout=timeout)
        except OSError as e:
            raise RVCError(f"連不到 RVC 伺服器 {self.cfg.host}:{self.cfg.port}，"
                           f"請先執行 scripts\\start_rvc_server.bat（{e.__class__.__name__}）") from e
        s.settimeout(None)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock = s
        threading.Thread(target=self._recv_loop, name="rvc-recv", daemon=True).start()

    def close(self):
        self.ready = False
        if self.sock:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def _recv_loop(self):
        sock = self.sock
        try:
            while True:
                kind, payload = recv_frame(sock)
                if kind == AUDIO:
                    if self._sent_at:
                        self.rtt_ms = 0.8 * self.rtt_ms + 0.2 * 1000 * (time.perf_counter() - self._sent_at.popleft())
                    if self.ready:
                        self.on_audio(self.info.get("sr", 48000), decode_audio(payload))
                elif kind == JSON:
                    msg = decode_json(payload)
                    if "id" in msg and msg["id"] in self._pending:
                        slot = self._pending[msg["id"]]
                        slot.append(msg)
                        slot[0].set()
                    elif msg.get("event") == "stats":
                        self.on_event({"type": "rvc_stats", "infer_ms": msg["infer_ms"],
                                       "budget_ms": msg["budget_ms"], "rtt_ms": round(self.rtt_ms, 1)})
        except (ConnectionError, OSError):
            pass
        finally:
            if self.sock is sock:
                self.sock = None
                self.ready = False
                for slot in list(self._pending.values()):
                    slot[0].set()
                self.on_event({"type": "rvc_disconnected"})

    def _request(self, cmd: str, params: dict | None = None, timeout: float = 120) -> dict:
        if not self.sock:
            raise RVCError("RVC 伺服器未連線")
        rid = next(self._ids)
        slot = [threading.Event()]
        self._pending[rid] = slot
        try:
            with self._send_lock:
                send_json(self.sock, {"id": rid, "cmd": cmd, "params": params or {}})
            if not slot[0].wait(timeout):
                raise RVCError(f"RVC 伺服器回應逾時（{cmd}）")
            if len(slot) < 2:
                raise RVCError("RVC 伺服器連線中斷")
            msg = slot[1]
            if not msg.get("ok"):
                raise RVCError(msg.get("error", "未知錯誤"))
            return msg.get("result") or {}
        finally:
            self._pending.pop(rid, None)

    # ---------- 模型 ----------
    def load(self, voice, out_sr: int) -> dict:
        if not voice.has_rvc:
            raise RVCError(f"{voice.name} 沒有 RVC 模型（voices/{voice.key}/rvc/*.pth）")
        self.ready = False
        self._reset_acc()
        params = {
            "pth": str(voice.rvc_pth.resolve()),
            "index": str(voice.rvc_index.resolve()) if voice.rvc_index else "",
            "out_sr": out_sr,
            "block_time": self.cfg.block_time, "crossfade_time": self.cfg.crossfade_time,
            "extra_time": self.cfg.extra_time, "f0method": self.cfg.f0method,
            "threshold": self.cfg.threshold, "rms_mix_rate": self.cfg.rms_mix_rate,
            **voice.rvc,
        }
        self.info = self._request("load", params)
        self.loaded_key = voice.key
        self.ready = True
        return self.info

    def set_params(self, **params) -> dict:
        was_ready = self.ready
        if {"block_time", "crossfade_time", "extra_time"} & params.keys():
            self.ready = False   # 區塊大小會變，先停止送音訊
            self._reset_acc()
        try:
            self.info = self._request("set", params)
        finally:
            self.ready = was_ready
        return self.info

    def reset(self):
        self._reset_acc()
        if self.sock:
            self._request("reset", timeout=5)

    # ---------- 音訊 ----------
    def _reset_acc(self):
        self._acc, self._acc_len = [], 0
        self._sent_at.clear()

    def feed(self, frame: np.ndarray):
        """收音執行緒呼叫：累積到一個區塊就送出。"""
        if not self.ready or not self.sock:
            return
        block = int(self.info.get("block_16k", 4000))
        self._acc.append(frame)
        self._acc_len += len(frame)
        while self._acc_len >= block:
            data = np.concatenate(self._acc)
            out, rest = data[:block], data[block:]
            self._acc, self._acc_len = ([rest] if len(rest) else []), len(rest)
            try:
                with self._send_lock:
                    send_audio(self.sock, out)
                self._sent_at.append(time.perf_counter())
            except OSError:
                self.close()
                return
