"""收音：麥克風 → 固定大小的 float32 小塊，丟進佇列。也負責找裝置、列出裝置給介面選。"""
from __future__ import annotations

import queue
import re
import sys
import threading
from pathlib import Path

import numpy as np

# Silero VAD v5 在 16 kHz 時一次吃 512 個取樣（32 ms）
FRAME_SAMPLES = 512
API_RANK = {"Windows WASAPI": 0, "MME": 1, "Windows DirectSound": 2}


def _enable_com() -> bool:
    """讓行程裡每個執行緒都能用 Windows COM。PortAudio 只初始化載入它的那個執行緒，從別的執行緒（網頁請求、
    快捷鍵）啟動 WASAPI 串流會失敗，還會附上不相干的舊訊息（「WdmSyncIoctl … Windows WDM-KS error 0」）。"""
    if sys.platform != "win32":
        return False
    import ctypes
    cookie = ctypes.c_void_p()
    return ctypes.windll.ole32.CoIncrementMTAUsage(ctypes.byref(cookie)) == 0    # 不釋放，到程式結束為止


_enable_com()


def _is_vb_cable_playback(name: str) -> bool:
    """VB-Cable 的播放端：一般版「CABLE Input (VB-Audio Virtual Cable)」、A/B 版「… (VB-Audio Cable A)」。
    有些電腦的裝置名稱前半段會變亂碼，所以看括號裡的驅動名稱。"""
    n = name.lower()
    return "cable input" in n or "cable-a input" in n or ("vb-audio" in n and "cable" in n and "voicemeeter" not in n)


def is_vb_cable(name: str) -> bool:
    """收音端與播放端都算（麥克風選到 CABLE Output 會讓自己的聲音繞回來）。"""
    n = name.lower()
    return _is_vb_cable_playback(name) or "cable output" in n or "cable-a output" in n


def find_device(name: str | int | None, kind: str, devices=None, hostapis=None) -> int | None:
    """用名稱找裝置編號。kind = "input" 或 "output"。None / "default" = 系統預設；"auto" = 自動找 VB-Cable。
    名稱完全相同的優先，其次是包含這段文字的。"""
    if name is None or isinstance(name, int) or str(name).lower() in ("", "default"):
        return name if isinstance(name, int) else None
    if devices is None:
        import sounddevice as sd
        devices, hostapis = sd.query_devices(), sd.query_hostapis()
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    if str(name).lower() == "auto":
        matches = [i for i, d in enumerate(devices) if d[key] > 0 and _is_vb_cable_playback(d["name"])]
        if not matches:
            raise ValueError("找不到 VB-Cable。請到 https://vb-audio.com/Cable/ 安裝 VB-CABLE（裝完要重開機），"
                             "或在設定的「輸出」選別的裝置")
    else:
        exact = [i for i, d in enumerate(devices) if d[key] > 0 and d["name"] == name]
        matches = exact or [i for i, d in enumerate(devices) if d[key] > 0 and name.lower() in d["name"].lower()]
    if not matches:
        raise ValueError(f"找不到{'麥克風' if kind == 'input' else '播放裝置'}「{name}」，可能被拔掉了")
    # 同一個裝置在 Windows 會出現在多個 host API，優先選 WASAPI（名稱完整），再來 MME
    return sorted(matches, key=lambda i: API_RANK.get(hostapis[devices[i]["hostapi"]]["name"], 3))[0]


# ---------------- VB-Cable：有沒有裝、通不通 ----------------
def _driver(name: str) -> str:
    """裝置名稱最後一組括號（驅動名稱）。VB-Cable A/B 版的名稱前半段可能是亂碼，只有這段可靠。"""
    m = re.findall(r"\(([^()]*)\)", name)
    return m[-1].strip().lower() if m else ""


def has_vb_cable(devices=None) -> bool:
    if devices is None:
        import sounddevice as sd
        devices = sd.query_devices()
    return any(d["max_output_channels"] > 0 and _is_vb_cable_playback(d["name"]) for d in devices)


def cable_capture_for(playback_name: str, devices, hostapis) -> int | None:
    """播放端（CABLE Input）對應的收音端（CABLE Output）：同一個驅動名稱、會收音的那個。"""
    drv = _driver(playback_name)
    ins = [i for i, d in enumerate(devices) if d["max_input_channels"] > 0 and is_vb_cable(d["name"])]
    same = [i for i in ins if drv and _driver(devices[i]["name"]) == drv]
    pick = same or ins
    if not pick:
        return None
    return sorted(pick, key=lambda i: API_RANK.get(hostapis[devices[i]["hostapi"]]["name"], 3))[0]


def discord_input_label(capture_name: str) -> str:
    """告訴使用者在 Discord 選哪個輸入裝置（用可讀的名字，不用可能是亂碼的完整名稱）。"""
    n = capture_name.lower()
    for v in ("a", "b"):
        if f"cable {v})" in n or f"cable-{v}" in n:
            return f"CABLE-{v.upper()} Output"
    return "CABLE Output"


def tone_snr(rec: np.ndarray, sr: int, freq: float) -> float:
    """錄音裡 freq 這個頻率比其他頻率大多少倍（中位數為底）。測試音通過時遠大於 30。"""
    if len(rec) < sr // 10:
        return 0.0
    mag = np.abs(np.fft.rfft(rec * np.hanning(len(rec))))
    hz = np.fft.rfftfreq(len(rec), 1 / sr)
    band = (hz > freq - 15) & (hz < freq + 15)
    floor = float(np.median(mag)) + 1e-9
    return float(mag[band].max() / floor) if band.any() else 0.0


DRIVERS = Path(__file__).resolve().parent.parent / "drivers"


def cable_setup_path() -> Path | None:
    """包裡附的 VB-CABLE 安裝檔（drivers/VBCABLE_Driver_Pack*/VBCABLE_Setup_x64.exe）。"""
    found = sorted(DRIVERS.glob("VBCABLE_Driver_Pack*/VBCABLE_Setup_x64.exe"))
    return found[-1] if found else None


CABLE_FIX = "重新開機後再試；還是不行就重裝 VB-CABLE（對安裝檔按右鍵「以系統管理員身分執行」）"


def cable_loopback(player, freq: float = 1000.0, seconds: float = 0.6) -> tuple[bool, str]:
    """往目前的輸出（CABLE Input）播一段測試音，同時從 CABLE Output 收音，確認虛擬線真的通。
    走 player.push，所以音量、軟限幅都跟真的講話一樣；側音開著的話自己也會聽到嗶一聲。"""
    import time

    import sounddevice as sd

    main = player.main
    if not _is_vb_cable_playback(main.name):
        return False, "「輸出」選的不是 VB-Cable，Discord 收不到。先把「輸出」改成「自動找 VB-Cable」"
    if getattr(player, "main_volume", 1.0) < 0.05:
        return False, "「輸出音量」是 0，Discord 聽不到。先把音量調大"
    devices, hostapis = sd.query_devices(), sd.query_hostapis()
    idx = cable_capture_for(main.name, devices, hostapis)
    if idx is None:
        return False, "找不到 VB-Cable 的收音端（CABLE Output）。" + CABLE_FIX
    sr = int(devices[idx]["default_samplerate"])
    chunks: list[np.ndarray] = []
    t = np.arange(int(main.sr * seconds)) / main.sr
    tone = (0.3 * np.sin(2 * np.pi * freq * t) * np.minimum(1, np.minimum(t, seconds - t) / 0.02)).astype(np.float32)
    try:
        with sd.InputStream(device=idx, samplerate=sr, channels=1, dtype="float32",
                            callback=lambda d, *_: chunks.append(d[:, 0].copy())):
            time.sleep(0.2)
            player.push(main.sr, tone)
            time.sleep(seconds + 0.6)
    except Exception as e:  # noqa: BLE001
        return False, f"打不開 VB-Cable 的收音端（{e}）。" + CABLE_FIX
    rec = np.concatenate(chunks) if chunks else np.zeros(0, np.float32)
    if tone_snr(rec, sr, freq) < 30:
        return False, "VB-Cable 沒有收到測試音。" + CABLE_FIX
    return True, f"通了。到 Discord 的「語音和視訊 → 輸入裝置」選「{discord_input_label(devices[idx]['name'])}」"


# ---------------- 插拔偵測 ----------------
# PortAudio 的裝置清單在初始化時就固定了，之後插拔都看不到；要整個重新初始化（會關掉所有開著的串流）。
# 所以平常用 Windows winmm 便宜地看裝置名單有沒有變，有變才由 Controller.rescan_devices() 全部關掉、重新初始化、再打開。
PA_LOCK = threading.RLock()     # 重新初始化時不能同時查裝置


def device_signature():
    """目前系統上的收音／播放裝置名稱（winmm，名稱最多 31 字，只拿來比較有沒有變）。不是 Windows 時回 None。"""
    import ctypes
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    class _InCaps(ctypes.Structure):
        _fields_ = [("wMid", wintypes.WORD), ("wPid", wintypes.WORD), ("vDriverVersion", wintypes.UINT),
                    ("szPname", wintypes.WCHAR * 32), ("dwFormats", wintypes.DWORD),
                    ("wChannels", wintypes.WORD), ("wReserved1", wintypes.WORD)]

    class _OutCaps(ctypes.Structure):
        _fields_ = _InCaps._fields_ + [("dwSupport", wintypes.DWORD)]

    mm = ctypes.windll.winmm
    out = []
    for count, caps_fn, caps_t in ((mm.waveInGetNumDevs, mm.waveInGetDevCapsW, _InCaps),
                                   (mm.waveOutGetNumDevs, mm.waveOutGetDevCapsW, _OutCaps)):
        names = []
        for i in range(count()):
            c = caps_t()
            if caps_fn(ctypes.c_size_t(i), ctypes.byref(c), ctypes.sizeof(c)) == 0:
                names.append(c.szPname)
        out.append(tuple(sorted(names)))
    return tuple(out)


def reinit_portaudio():
    """重新初始化 PortAudio，讓新插上的裝置出現。呼叫前所有串流都要先關掉。"""
    import sounddevice as sd
    with PA_LOCK:
        sd._terminate()
        sd._initialize()


def list_devices(devices=None, hostapis=None) -> dict:
    """給介面選的裝置清單：每個裝置只列一次（優先 WASAPI 的完整名稱）。"""
    if devices is None:
        import sounddevice as sd
        with PA_LOCK:
            devices, hostapis = sd.query_devices(), sd.query_hostapis()
    best: dict[tuple[str, str], tuple[int, str]] = {}
    for d in devices:
        rank = API_RANK.get(hostapis[d["hostapi"]]["name"], 3)
        if rank > 1 or "音效對應表" in d["name"] or "Sound Mapper" in d["name"]:
            continue    # 「音效對應表」是 Windows 的虛擬裝置，等於系統預設，選單裡已經有了
        for kind, key in (("inputs", "max_input_channels"), ("outputs", "max_output_channels")):
            if d[key] > 0:
                # MME 名稱最多 31 字，跟 WASAPI 的完整名稱開頭一樣時視為同一個裝置
                same = next((k for k in best if k[0] == kind and (k[1].startswith(d["name"]) or d["name"].startswith(k[1]))), None)
                if same is None:
                    best[(kind, d["name"])] = (rank, d["name"])
                elif rank < best[same][0]:
                    del best[same]
                    best[(kind, d["name"])] = (rank, d["name"])
    out = {"inputs": [], "outputs": []}
    for (kind, _), (_, name) in best.items():
        out[kind].append({"name": name, "cable": is_vb_cable(name)})
    return out


class AudioCapture:
    def __init__(self, device: str | int | None, sample_rate: int = 16000):
        self.sample_rate = sample_rate
        self.choice = device                    # 使用者選的（名稱或 None = 系統預設）
        self.device = find_device(device, "input")
        self.name = ""
        self.frames: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=1000)
        self._stream = None
        self._lock = threading.Lock()

    def _callback(self, indata, frames, time_info, status):
        if status:
            print(f"[收音] {status}")
        try:
            self.frames.put_nowait(indata[:, 0].copy())
        except queue.Full:
            pass  # 下游卡住時寧可丟音訊也不要卡住 PortAudio

    def start(self):
        import sounddevice as sd

        dev = self.device if self.device is not None else sd.default.device[0]
        extra = None
        if sd.query_hostapis(sd.query_devices(dev)["hostapi"])["name"] == "Windows WASAPI":
            extra = sd.WasapiSettings(auto_convert=True)   # WASAPI 不會自己轉成 16 kHz
        self._stream = sd.InputStream(
            device=self.device, channels=1, samplerate=self.sample_rate,
            blocksize=FRAME_SAMPLES, dtype="float32", callback=self._callback, extra_settings=extra,
        )
        self._stream.start()
        self.name = sd.query_devices(self._stream.device)["name"]
        print(f"[收音] 使用麥克風：{self.name}")

    def set_device(self, choice: str | None):
        """執行中換麥克風；打不開就換回原本的並丟出錯誤。"""
        with self._lock:
            old_choice, old_device = self.choice, self.device
            was_running = self._stream is not None     # 啟動時沒有麥克風的話，原本就沒在收音
            self.stop()
            try:
                self.device = find_device(choice, "input")
                self.choice = choice
                self.start()
            except Exception:
                self.choice, self.device = old_choice, old_device
                if was_running:
                    self.start()
                raise

    def reopen(self) -> str:
        """PortAudio 重新初始化後重新打開（裝置編號可能變了，用名稱重新找）。
        選的麥克風不在就先用系統預設，`choice` 不變，插回來下次重新打開時會換回去。
        回傳要告訴使用者的話（空字串 = 照原本的開好了）。"""
        with self._lock:
            self.stop()
            had = self.name
            try:
                self.device = find_device(self.choice, "input")
                self.start()
                return "" if self.name == had else f"麥克風：{self.name}"
            except Exception as e:  # noqa: BLE001
                if self.choice in (None, "", "default"):
                    self.name = ""
                    return f"找不到麥克風，插上就會自動接上（{e}）"
                try:
                    self.device = None
                    self.start()
                    return f"找不到麥克風「{self.choice}」，先用系統預設（{self.name}）；插回來會自動換回去"
                except Exception as e2:  # noqa: BLE001
                    self.name = ""
                    return f"找不到麥克風，插上就會自動接上（{e2}）"

    def stop(self):
        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None


class Passthrough:
    """原始聲音：另外開一路麥克風，用輸出裝置的取樣率（通常 48 kHz，不是辨識用的 16 kHz）收音，
    每 10 ms 直接交給 player.push_raw 送到 VB-Cable，不經過任何變聲。關掉時整路收掉。"""

    def __init__(self, device, player):
        import sounddevice as sd

        self.player = player
        self.sr = int(player.output_sr)
        dev = device if device is not None else sd.default.device[0]
        extra = None
        if sd.query_hostapis(sd.query_devices(dev)["hostapi"])["name"] == "Windows WASAPI":
            extra = sd.WasapiSettings(auto_convert=True)   # 麥克風本身不是這個取樣率時讓 Windows 轉
        self._stream = sd.InputStream(
            device=device, channels=1, samplerate=self.sr, blocksize=self.sr // 100,
            dtype="float32", latency="low", callback=self._callback, extra_settings=extra,
        )
        self._stream.start()

    def _callback(self, indata, frames, time_info, status):
        self.player.push_raw(self.sr, indata[:, 0].copy())

    def close(self):
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:  # noqa: BLE001 — 已經關了
            pass
