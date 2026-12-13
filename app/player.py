"""播放：把 TTS 吐出的 PCM 推進緩衝，OutputStream 從緩衝拿資料送到 VB-Cable（和選用的耳機監聽）。
音效板的音效走另一條緩衝、混進去一起播，不會被講話的聲音排在後面或被 trim() 切掉。"""
from __future__ import annotations

import collections
import threading
from math import gcd

import numpy as np
from scipy.signal import resample_poly

from .audio_io import find_device
from .loudness import LIMIT_CEIL, LIMIT_KNEE, Leveler, soft_limit  # noqa: F401 — 舊的 import 路徑照樣能用


def resample(pcm: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    if sr_in == sr_out or len(pcm) == 0:
        return pcm
    g = gcd(sr_in, sr_out)
    return resample_poly(pcm, sr_out // g, sr_in // g).astype(np.float32)


class LinearResampler:
    """有狀態的線性內插重新取樣：給「原始聲音」這種每次只有 10 ms 的小塊用。
    resample_poly 每塊各自濾波，塊與塊的接縫會有喀喀聲；這個會記住上一塊的尾巴，接起來是連續的。"""

    def __init__(self, sr_in: int, sr_out: int):
        self.sr_in, self.sr_out = sr_in, sr_out
        self.step = sr_in / sr_out
        self.pos = 0.0          # 下一個輸出取樣在「上一塊最後一個取樣＋這一塊」裡的位置
        self.prev = 0.0

    def __call__(self, x: np.ndarray) -> np.ndarray:
        if self.sr_in == self.sr_out or len(x) == 0:
            return x
        buf = np.concatenate(([self.prev], x)).astype(np.float32)
        last = len(buf) - 1
        n = max(0, int(np.ceil((last - self.pos) / self.step)))
        t = self.pos + self.step * np.arange(n)
        out = np.interp(t, np.arange(len(buf)), buf).astype(np.float32)
        self.pos = (self.pos + self.step * n) - last
        self.prev = float(buf[-1])
        return out


class _Sink:
    """單一輸出裝置。緩衝是 deque of ndarray，callback 從頭取。"""

    _fx = None      # 音效板正在播的音效（一次一個，新的取代舊的）
    _fx_pos = 0
    _gain = None    # callback 上一塊用的音量；None = 還沒播過

    def __init__(self, device, volume: float = 1.0):
        import sounddevice as sd

        self.device = find_device(device, "output")
        info = sd.query_devices(self.device if self.device is not None else sd.default.device[1])
        self.sr = int(info["default_samplerate"])
        self.channels = min(2, int(info["max_output_channels"]))
        self.name = info["name"]
        self.volume = volume
        self._buf: collections.deque[np.ndarray] = collections.deque()
        self._lock = threading.Lock()
        self._stream = sd.OutputStream(
            device=self.device, samplerate=self.sr, channels=self.channels,
            dtype="float32", blocksize=0, latency="low", callback=self._callback,
        )

    def start(self):
        self._stream.start()

    def push(self, pcm: np.ndarray):
        with self._lock:            # 音量在 callback 才套，調了馬上聽得到（不用等緩衝播完）
            self._buf.append(pcm)

    def clear(self):
        with self._lock:
            self._buf.clear()

    def play_fx(self, pcm: np.ndarray, pos: float = 0.0):
        with self._lock:
            self._fx, self._fx_pos = pcm, min(max(0, int(pos * self.sr)), len(pcm))

    def seek_fx(self, pos: float) -> bool:
        """正在播的音效跳到第 pos 秒。沒有在播就回 False。"""
        with self._lock:
            if self._fx is None:
                return False
            self._fx_pos = min(max(0, int(pos * self.sr)), len(self._fx))
            return True

    @property
    def fx_pos(self) -> float:
        with self._lock:
            return 0.0 if self._fx is None else self._fx_pos / self.sr

    def stop_fx(self):
        with self._lock:
            self._fx = None

    @property
    def fx_pending(self) -> int:
        with self._lock:
            return 0 if self._fx is None else len(self._fx) - self._fx_pos

    def trim(self, max_samples: int):
        """緩衝超過 max_samples 就丟掉最舊的資料。"""
        with self._lock:
            total = sum(len(b) for b in self._buf)
            while total > max_samples and self._buf:
                head = self._buf[0]
                drop = min(len(head), total - max_samples)
                if drop == len(head):
                    self._buf.popleft()
                else:
                    self._buf[0] = head[drop:]
                total -= drop

    @property
    def pending_samples(self) -> int:
        with self._lock:
            return sum(len(b) for b in self._buf)

    def _callback(self, outdata, frames, time_info, status):
        out = np.zeros(frames, dtype=np.float32)
        filled = 0
        with self._lock:
            while filled < frames and self._buf:
                head = self._buf[0]
                take = min(frames - filled, len(head))
                out[filled:filled + take] = head[:take]
                filled += take
                if take == len(head):
                    self._buf.popleft()
                else:
                    self._buf[0] = head[take:]
            fx = self._fx
            if fx is not None:
                n = min(frames, len(fx) - self._fx_pos)
                out[:n] += fx[self._fx_pos:self._fx_pos + n]
                self._fx_pos += n
                if self._fx_pos >= len(fx):
                    self._fx = None
        vol = self.volume
        if self._gain is not None and self._gain != vol:
            out *= np.linspace(self._gain, vol, frames, dtype=np.float32)   # 音量滑順地過去，才不會喀一聲
        elif vol != 1.0:
            out *= vol
        self._gain = vol
        out = soft_limit(out)       # 調大音量、講話＋音效疊起來可能超過，平滑壓下來
        np.clip(out, -1.0, 1.0, out=out)
        outdata[:] = out[:, None]  # 單聲道複製到所有聲道

    def close(self):
        self._stream.stop()
        self._stream.close()


class _NullSink:
    """完全沒有播放裝置時的替身：收到的聲音直接丟掉，讓程式照樣開起來、介面能顯示錯誤。"""

    device = None
    sr = 48000
    channels = 1
    name = ""
    pending_samples = 0
    fx_pending = 0

    def __init__(self, volume: float = 1.0):
        self.volume = volume

    fx_pos = 0.0

    def play_fx(self, pcm, pos: float = 0.0):
        pass

    def seek_fx(self, pos: float) -> bool:
        return False

    def stop_fx(self):
        pass

    def start(self):
        pass

    def push(self, pcm):
        pass

    def clear(self):
        pass

    def trim(self, max_samples: int):
        pass

    def close(self):
        pass


class OneOff:
    """設定引導的「試一句」：直接播到使用者選的裝置，不經過送到 Discord 的主輸出。播完由呼叫端關掉。"""

    def __init__(self, device):
        from .audio_io import _is_vb_cable_playback

        self.sink = _Sink(device)
        self.name = self.sink.name
        if _is_vb_cable_playback(self.name):
            self.close()
            raise ValueError("這個裝置是 VB-Cable，自己聽不到。選你的耳機或喇叭")
        self.sink.start()

    def push(self, sr: int, pcm: np.ndarray):
        self.sink.push(resample(pcm, sr, self.sink.sr))

    def clear(self):
        self.sink.clear()

    @property
    def is_playing(self) -> bool:
        return self.sink.pending_samples > 0

    def close(self):
        try:
            self.sink.close()
        except Exception:  # noqa: BLE001 — 還沒開始或已經關了
            pass


class Player:
    """主輸出（VB-Cable）＋選用的監聽（自己耳機聽）。監聽可以在執行中開關。"""

    def __init__(self, output_device, monitor_device=None, monitor_volume: float = 0.6, silent: bool = False):
        self.output_choice = output_device      # "auto" = 自動找 VB-Cable，或裝置名稱
        # silent：連系統預設都打不開（電腦沒有任何播放裝置），先用不出聲的替身
        self.main = _NullSink() if silent else _Sink(output_device)
        self.main_volume = 1.0                  # 送到 Discord 的音量（介面可調 0–2）
        self.monitor: _Sink | None = None
        self.monitor_device = monitor_device if monitor_device is not None else "default"
        self.monitor_volume = monitor_volume
        self._started = False
        self.sinks = [self.main]          # 整個換掉，播放執行緒不會讀到改到一半的 list
        # 自動平衡音量：講話的聲音（變聲、語音克隆）和原始聲音各一個，都調到跟音效板一樣的響度
        self.level_voice = Leveler()
        self.level_raw = Leveler()
        print(f"[播放] 輸出到：{self.main.name or '（沒有播放裝置）'}（{self.main.sr} Hz）")
        if monitor_device is not None:
            self.set_monitor(True)

    def start(self):
        self._started = True
        for s in self.sinks:
            s.start()

    def set_monitor(self, on: bool):
        """打開時送一份到監聽裝置（default = 系統預設輸出，通常就是你的耳機）。"""
        if on and self.monitor is None:
            from .audio_io import _is_vb_cable_playback

            s = _Sink(self.monitor_device, volume=self.monitor_volume)
            if _is_vb_cable_playback(s.name) or s.name == self.main.name:
                s.close()
                raise ValueError("側音裝置跟輸出是同一個，聲音會重複送進去。"
                                 "在「側音裝置」選你的耳機")
            if self._started:
                s.start()
            self.monitor = s
            self.sinks = [self.main, s]
            print(f"[播放] 監聽：{s.name}（{s.sr} Hz）")
        elif not on and self.monitor is not None:
            s, self.monitor = self.monitor, None
            self.sinks = [self.main]
            s.close()

    def set_monitor_device(self, choice):
        """換監聽裝置（"default" = 系統預設播放裝置）；監聽開著就立刻換過去，失敗時退回原本的。"""
        old = self.monitor_device
        self.monitor_device = choice or "default"
        if self.monitor is not None:
            self.set_monitor(False)
            try:
                self.set_monitor(True)
            except Exception:
                self.monitor_device = old
                self.set_monitor(True)
                raise

    def set_main(self, choice):
        """換送到 Discord 的裝置。回傳取樣率有沒有變（RVC 要依新的取樣率重新載入）。"""
        new = _Sink(choice, volume=self.main_volume)
        if self.monitor is not None and new.name == self.monitor.name:
            new.close()
            raise ValueError("輸出裝置不能跟側音裝置一樣")
        if self._started:
            new.start()
        old, self.main = self.main, new
        self.output_choice = choice
        self.sinks = [new] + ([self.monitor] if self.monitor else [])
        old.close()
        print(f"[播放] 輸出到：{new.name}（{new.sr} Hz）")
        return new.sr != old.sr

    def set_main_volume(self, v: float):
        self.main_volume = v
        self.main.volume = v

    def set_monitor_volume(self, v: float):
        self.monitor_volume = v
        if self.monitor is not None:
            self.monitor.volume = v

    @property
    def auto_level(self) -> bool:
        return self.level_voice.enabled

    def set_auto_level(self, on: bool):
        self.level_voice.enabled = self.level_raw.enabled = bool(on)

    def reset_level(self):
        """換聲音、換模式：重新估計響度（新的聲音可能本來就比較大聲或小聲）。"""
        self.level_voice.reset()
        self.level_raw.reset()

    def push(self, sr: int, pcm: np.ndarray):
        pcm = self.level_voice(sr, pcm)
        for s in self.sinks:
            s.push(resample(pcm, sr, s.sr))

    RAW_MAX_S = 0.12    # 原始聲音：麥克風和輸出的時脈不同步，緩衝超過就丟舊的，延遲才不會越積越多

    def push_raw(self, sr: int, pcm: np.ndarray):
        """原始聲音：麥克風的小塊直接送出去。取樣率不同的裝置（例如側音）用有狀態的重新取樣，接縫才不會喀喀響。"""
        pcm = self.level_raw(sr, pcm)
        rs = getattr(self, "_raw_rs", None)
        if rs is None:
            rs = self._raw_rs = {}
        for s in self.sinks:
            r = rs.get(id(s))
            if r is None or r.sr_in != sr or r.sr_out != s.sr:
                r = rs[id(s)] = LinearResampler(sr, s.sr)
            s.push(r(pcm))
            s.trim(int(self.RAW_MAX_S * s.sr))

    def clear(self):
        for s in self.sinks:
            s.clear()

    def play_fx(self, sr: int, pcm: np.ndarray, pos: float = 0.0):
        """音效板：混進輸出一起播（不影響講話的聲音），從第 pos 秒開始。"""
        ready = [(s, resample(pcm, sr, s.sr)) for s in self.sinks]   # 先都準備好再一起開始，輸出和側音才同步
        for s, x in ready:
            s.play_fx(x, pos)

    def seek_fx(self, pos: float) -> bool:
        """正在播的音效跳到第 pos 秒；已經播完就回 False。"""
        return [s.seek_fx(pos) for s in self.sinks][0]

    @property
    def fx_pos(self) -> float:
        return self.main.fx_pos

    def stop_fx(self):
        for s in self.sinks:
            s.stop_fx()

    @property
    def fx_playing(self) -> bool:
        return self.main.fx_pending > 0

    def trim(self, max_seconds: float):
        for s in self.sinks:
            s.trim(int(max_seconds * s.sr))

    @property
    def output_sr(self) -> int:
        return self.main.sr

    @property
    def is_playing(self) -> bool:
        return self.main.pending_samples > 0

    def close(self):
        for s in self.sinks:
            s.close()

    def reopen(self) -> tuple[bool, list[str]]:
        """PortAudio 重新初始化之後（呼叫前要先 close()）：照 output_choice / monitor_device 重新打開。
        選的輸出不在就先用系統預設（output_choice 不變，插回來下次重新打開時換回去）。
        回傳（取樣率有沒有變, 要告訴使用者的話）。"""
        old_sr, had_main, had_mon = self.main.sr, self.main.name, self.monitor is not None
        notes = []
        try:
            main = _Sink(self.output_choice, volume=self.main_volume)
        except Exception as e:  # noqa: BLE001
            try:
                main = _Sink(None, volume=self.main_volume)
                what = "VB-Cable" if str(self.output_choice).lower() == "auto" else f"輸出裝置「{self.output_choice}」"
                notes.append(f"找不到{what}，先用系統預設（{main.name}），Discord 收不到")
            except Exception:  # noqa: BLE001
                main = _NullSink(self.main_volume)
                notes.append(f"找不到任何播放裝置，現在講話不會出聲（{e}）")
        if main.name and main.name != had_main and not notes:
            notes.append(f"輸出裝置：{main.name}")
        self.main, self.monitor = main, None
        self.sinks = [main]
        self._raw_rs = {}
        if self._started:
            main.start()
        if had_mon:
            try:
                self.set_monitor(True)
            except Exception as e:  # noqa: BLE001
                notes.append(f"側音裝置打不開，先關掉側音（{e}）")
        return main.sr != old_sr, notes
