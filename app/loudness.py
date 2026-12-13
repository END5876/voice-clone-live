"""響度：讓送到 Discord 的每一種聲音（原始聲音、即時變聲、語音克隆、音效板）聽起來差不多大聲。

量法照 ITU-R BS.1770（Discord、YouTube 的響度標準用的那套）的精神：
K 加權（低頻算輕一點、高頻算重一點，接近人耳）→ 100 ms 一塊算能量 → 太小聲的塊（停頓、底噪）不算。
單位是 LUFS（跟 dBFS 差不多的刻度，−20 大約是正常講話）。

- `measure()` / `level_clip()`：整段音檔（音效板）一次量好、一次調好。
- `Leveler`：即時的聲音（一小塊一小塊進來）用的自動增益：只在有在講話時量，
  停頓時維持原本的增益（不會把底噪拉大），音量慢慢變過去（不會忽大忽小）。
"""
from __future__ import annotations

import threading

import numpy as np
from scipy.signal import lfilter, lfilter_zi

TARGET_LUFS = -20.0     # 所有聲音的目標響度（約 −20 dBFS 的正常講話）
LIMIT_KNEE = 0.7        # 跟 player.soft_limit 一樣：超過約 −3 dBFS 開始平滑壓縮
LIMIT_CEIL = 0.95


def soft_limit(x: np.ndarray) -> np.ndarray:
    a = np.abs(x)
    over = a > LIMIT_KNEE
    if not over.any():
        return x
    y = x.copy()
    room = LIMIT_CEIL - LIMIT_KNEE
    y[over] = np.sign(x[over]) * (LIMIT_KNEE + room * np.tanh((a[over] - LIMIT_KNEE) / room))
    return y


_K_CACHE: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}


def k_filter(sr: int):
    """BS.1770 的 K 加權（高架濾波＋高通），依取樣率算係數。回傳 (b1, a1, b2, a2)。"""
    if sr in _K_CACHE:
        return _K_CACHE[sr]
    # 高架：+4 dB、約 1.7 kHz 以上
    g, q, fc = 3.999843853973347, 0.7071752369554196, 1681.974450955533
    a_ = 10 ** (g / 40)
    w0 = 2 * np.pi * fc / sr
    al, c = np.sin(w0) / (2 * q), np.cos(w0)
    sa = 2 * np.sqrt(a_) * al
    b1 = np.array([a_ * ((a_ + 1) + (a_ - 1) * c + sa), -2 * a_ * ((a_ - 1) + (a_ + 1) * c),
                   a_ * ((a_ + 1) + (a_ - 1) * c - sa)])
    a1 = np.array([(a_ + 1) - (a_ - 1) * c + sa, 2 * ((a_ - 1) - (a_ + 1) * c), (a_ + 1) - (a_ - 1) * c - sa])
    # 高通：約 38 Hz
    q, fc = 0.5003270373238773, 38.13547087602444
    w0 = 2 * np.pi * fc / sr
    al, c = np.sin(w0) / (2 * q), np.cos(w0)
    b2 = np.array([(1 + c) / 2, -(1 + c), (1 + c) / 2])
    a2 = np.array([1 + al, -2 * c, 1 - al])
    _K_CACHE[sr] = out = (b1 / a1[0], a1 / a1[0], b2 / a2[0], a2 / a2[0])
    return out


def _lufs(ms: float) -> float:
    return -0.691 + 10 * np.log10(max(ms, 1e-12))


ABS_GATE = -60.0        # 比這小聲的塊不算（停頓、底噪）
REL_GATE = -12.0        # 比整段平均小聲這麼多的也不算（音樂裡的安靜段落、講話的尾音）


def measure(x: np.ndarray, sr: int) -> float | None:
    """整段的響度（LUFS）；幾乎沒有聲音回 None。"""
    if len(x) < sr // 20:
        return None
    b1, a1, b2, a2 = k_filter(sr)
    y = lfilter(b2, a2, lfilter(b1, a1, x.astype(np.float64)))
    n = max(1, sr // 10)
    blocks = len(y) // n
    if blocks == 0:
        ms = np.array([np.mean(y * y)])
    else:
        ms = np.mean(y[:blocks * n].reshape(blocks, n) ** 2, axis=1)
    lu = -0.691 + 10 * np.log10(np.maximum(ms, 1e-12))
    keep = ms[lu > ABS_GATE]
    if len(keep) == 0:
        return None
    rel = _lufs(float(np.mean(keep))) + REL_GATE
    keep = ms[(lu > ABS_GATE) & (lu > rel)]
    return _lufs(float(np.mean(keep)))


CLIP_PEAK_MAX = 2.0     # 整段音檔拉大時，最大值最多到這裡（超過的部分由軟限幅壓下來）；再多會聽得出破音


def level_clip(x: np.ndarray, sr: int, target: float = TARGET_LUFS) -> np.ndarray:
    """把整段音檔調到 target 響度。太尖的（最大值很大、平均很小）不硬拉，免得破音。"""
    lu = measure(x, sr)
    peak = float(np.abs(x).max()) if len(x) else 0.0
    if lu is None or peak < 1e-4:
        return x
    gain = min(10 ** ((target - lu) / 20), CLIP_PEAK_MAX / peak)
    return soft_limit((x * gain).astype(np.float32)).astype(np.float32)


class Leveler:
    """即時自動增益：一塊一塊進來的聲音，慢慢調到 target 響度。

    - 只有「在講話」的塊（夠大聲、而且不比目前估計小太多）才更新估計，停頓時增益不動，底噪不會被拉大。
    - 剛開始（或換聲音後 reset()）估計得快一點，之後慢一點，不會一個字一個字地忽大忽小。
    - 增益限制在 MIN_DB～MAX_DB，往上慢、往下快（突然大聲時馬上壓下來）。
    - 增益在一塊之內線性過渡，不會喀一聲。
    """

    GATE = -50.0        # 比這小聲的塊當作沒在講話（LUFS）
    REL = -18.0         # 比目前估計小聲這麼多的也不算（尾音、呼吸）
    MIN_DB, MAX_DB = -18.0, 12.0
    TAU_FAST, TAU_SLOW = 0.3, 2.0       # 估計的時間常數（秒）：前 WARM_S 秒用快的
    WARM_S = 1.5
    UP_DB_S, DOWN_DB_S = 6.0, 30.0      # 增益每秒最多變多少 dB

    def __init__(self, target: float = TARGET_LUFS):
        self.target = target
        self.enabled = True
        self._lock = threading.Lock()
        self._sr = None
        self._zi = None
        self.gain_db = 0.0
        self.reset()

    def reset(self):
        """換聲音、換模式時：重新估計（增益先維持，再很快調到新的聲音）。"""
        with self._lock:
            self.est = None         # 目前估計的響度（LUFS），None = 還沒聽到講話
            self.active_s = 0.0

    def _filter(self, x: np.ndarray, sr: int) -> np.ndarray:
        b1, a1, b2, a2 = k_filter(sr)
        if self._sr != sr or self._zi is None:
            self._sr = sr
            self._zi = [lfilter_zi(b1, a1) * 0.0, lfilter_zi(b2, a2) * 0.0]
        y, self._zi[0] = lfilter(b1, a1, x, zi=self._zi[0])
        y, self._zi[1] = lfilter(b2, a2, y, zi=self._zi[1])
        return y

    def __call__(self, sr: int, x: np.ndarray) -> np.ndarray:
        if len(x) == 0:
            return x
        with self._lock:
            dur = len(x) / sr
            y = self._filter(x.astype(np.float64), sr)
            lu = _lufs(float(np.mean(y * y)))
            if lu > self.GATE and (self.est is None or lu > self.est + self.REL):
                if self.est is None:
                    self.est = lu
                else:
                    tau = self.TAU_FAST if self.active_s < self.WARM_S else self.TAU_SLOW
                    a = min(1.0, dur / tau)
                    # 在能量上平均（不是在 dB 上），大聲的字比較有份量
                    self.est = _lufs((1 - a) * 10 ** ((self.est + 0.691) / 10) + a * 10 ** ((lu + 0.691) / 10))
                self.active_s += dur
            prev = self.gain_db
            if self.enabled and self.est is not None:
                want = min(self.MAX_DB, max(self.MIN_DB, self.target - self.est))
            else:
                want = 0.0 if not self.enabled else prev
            # 這一塊本身就會太大聲時，馬上壓（不等估計）
            if self.enabled and lu > self.GATE:
                want = min(want, self.target + 9.0 - lu)
            step = (self.UP_DB_S if want > prev else self.DOWN_DB_S) * dur
            if not self.enabled:
                step = 1e9
            new = prev + max(-step, min(step, want - prev))
            self.gain_db = new
        if prev == new == 0.0:
            return x
        g0, g1 = 10 ** (prev / 20), 10 ** (new / 20)
        if g0 == g1:
            return (x * g1).astype(np.float32)
        return (x * np.linspace(g0, g1, len(x), dtype=np.float32)).astype(np.float32)
