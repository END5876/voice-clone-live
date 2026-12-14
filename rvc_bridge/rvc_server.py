"""RVC 即時變聲橋接伺服器。

用 RVC WebUI 自己的 Python 執行（它的套件 fairseq/faiss 等不需要裝進 voice-clone-live 的環境）：

    D:\\RVC\\runtime\\python.exe -I rvc_server.py --rvc-dir D:\\RVC

voice-clone-live 連到 127.0.0.1:9890，送 16 kHz 麥克風音訊區塊，收回變聲後的音訊。
推論、緩衝與 SOLA 交叉淡化照 RVC 官方 realtime_gui.py 的做法。
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import os
import shutil
import socket
import sys
import tempfile
import time
import traceback
import types
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)  # -I 模式不會自動加入腳本所在資料夾

import numpy as np  # noqa: E402

from protocol import AUDIO, JSON, decode_audio, decode_json, recv_frame, send_audio, send_json  # noqa: E402

DEFAULTS = {
    "pitch": 0,            # 半音
    "formant": 0.0,        # 共振峰偏移（半音）
    "index_rate": 0.5,
    "f0method": "rmvpe",   # rmvpe | fcpe | pm
    "threshold": -60,      # dB，-60 = 關閉靜音門檻
    "rms_mix_rate": 0.0,   # 0 = 完全跟隨你的音量起伏，1 = 用模型自己的
    "denoise": False,      # 輸入降噪（官方 GUI 的 TorchGate）：推論前先壓掉麥克風底噪，多一個交叉淡化的延遲（50 ms）
    "block_time": 0.25,
    "crossfade_time": 0.05,
    "extra_time": 2.5,
    "out_sr": 0,           # 0 = 模型取樣率
}
MAX_FILE_S = 20 * 60     # 音檔轉換最長 20 分鐘
UVR_MODEL = "HP5_only_main_vocal"   # 去背景聲：只留主要人聲（官方 WebUI 的 UVR5 模型）
UVR_AGG = 10                        # 人聲提取激進程度（WebUI 預設）
PRE_SR = 44100                      # 剪片段、去背景聲用的取樣率（UVR5 模型吃 44.1 kHz）
PROTECT = 0.33           # 保護子音與呼吸聲（官方 WebUI 預設）
FILTER_RADIUS = 3        # 音高中值濾波（官方 WebUI 預設）
HOT_KEYS = {"pitch", "formant", "index_rate", "f0method", "threshold", "rms_mix_rate", "denoise"}
NOISE_WIN, NOISE_PART = 800, 4  # 底噪參考：0.05 秒一段，拿最安靜的四分之一
DENOISE_DECREASE = 0.9   # 官方 GUI 的 prop_decrease：底噪壓掉九成，不壓到全靜音（聽起來比較自然）
BUFFER_KEYS = {"block_time", "crossfade_time", "extra_time", "out_sr"}


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def _is_ascii(p: str) -> bool:
    return all(ord(c) < 128 for c in p)


def ascii_safe(path: str, rvc_dir: str) -> str:
    """faiss 在 Windows 讀不了含中文的路徑；必要時複製到純英文路徑。"""
    if not path or _is_ascii(path):
        return path
    candidates = [os.path.join(rvc_dir, "TEMP", "vcl"),
                  os.path.join(os.environ.get("PUBLIC", ""), "vcl_rvc"),
                  os.path.join(tempfile.gettempdir(), "vcl_rvc")]
    target_dir = next((d for d in candidates if d and _is_ascii(d)), None)
    if target_dir is None:
        raise RuntimeError(f"路徑含中文且找不到純英文的暫存位置：{path}")
    os.makedirs(target_dir, exist_ok=True)
    st = os.stat(path)
    tag = hashlib.sha1(f"{path}|{st.st_mtime}|{st.st_size}".encode("utf-8")).hexdigest()[:12]
    dst = os.path.join(target_dir, tag + os.path.splitext(path)[1])
    if not os.path.exists(dst):
        shutil.copyfile(path, dst)
        log(f"含中文路徑，已複製到 {dst}")
    return dst


def read_wav(path: str) -> tuple[int, np.ndarray]:
    """讀 16-bit wav（只用標準函式庫），多聲道混成單聲道 float32。"""
    with wave.open(path, "rb") as w:
        sr, ch = w.getframerate(), w.getnchannels()
        if w.getsampwidth() != 2:
            raise ValueError(f"只支援 16-bit wav：{path}")
        a = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768
    return sr, (a.reshape(-1, ch).mean(axis=1) if ch > 1 else a)


class NoAudio(ValueError):
    pass


def decode_segment(path: str, sr: int, start: float = 0.0, end: float | None = None) -> np.ndarray:
    """用 av 解碼（各種格式都吃）成單聲道 float32，只取 start～end 秒（先跳到 start 附近，長影片不必整段解碼）。"""
    import av
    chunks, t0 = [], None
    with av.open(path) as c:
        st = next((x for x in c.streams if x.type == "audio"), None)
        if st is None:
            raise NoAudio("這個檔案裡沒有聲音")
        if start > 0:
            c.seek(int(start * av.time_base))    # 往前跳到最近的關鍵影格
        rs = av.AudioResampler(format="flt", layout="mono", rate=sr)
        for f in c.decode(st):
            if end is not None and f.time is not None and f.time > end:
                break
            if t0 is None:
                t0 = f.time if f.time is not None else 0.0
            chunks += [o.to_ndarray().reshape(-1) for o in rs.resample(f)]
        chunks += [o.to_ndarray().reshape(-1) for o in rs.resample(None)]
    a = np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(0, np.float32)
    a = a[max(0, int(round((start - (t0 or 0.0)) * sr))):]
    if end is not None:
        a = a[:max(0, int(round((end - start) * sr)))]
    return a


def write_wav(path: str, pcm: np.ndarray, sr: int):
    """寫成 16-bit 單聲道 wav（只用標準函式庫）。"""
    if pcm.dtype != np.int16:
        pcm = (np.clip(pcm.astype(np.float32), -1.0, 1.0) * 32767).astype(np.int16)
    tmp = path + ".part"
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sr))
        w.writeframes(np.ascontiguousarray(pcm, dtype="<i2").tobytes())
    os.replace(tmp, path)


class _IndexShim:
    """新版 RVC（20240604，infer/lib/rtrvc.py）的即時推論只要 faiss 找回的鄰居有一個是 -1，整塊就不用索引
    （印「Invalid index. You MUST use added_xxxx.index」）。索引是 nprobe 1 時，鄰近的分群不到 8 筆就會補 -1，
    實測講話時幾乎每塊都這樣，等於索引沒在用。舊版（1006）不檢查：-1 指到最後一筆、距離無限大、權重接近 0，
    只用找到的鄰居。這裡把 -1 換成最後一筆的編號，讓新版的結果跟舊版一樣。"""

    def __init__(self, index):
        self._index = index

    def search(self, x, k):
        score, ix = self._index.search(x, k)
        if (ix < 0).any():
            ix = np.where(ix < 0, self._index.ntotal - 1, ix)
        return score, ix

    def __getattr__(self, name):
        return getattr(self._index, name)


def _shim_index(rvc):
    idx = getattr(rvc, "index", None)
    if idx is not None and not isinstance(idx, _IndexShim) and hasattr(idx, "search") and hasattr(idx, "ntotal"):
        rvc.index = _IndexShim(idx)


class Engine:
    def __init__(self, rvc_dir: str, rvc_module=None, config=None, offline=None, denoiser=None):
        import torch

        self.torch = torch
        self.rvc_dir = rvc_dir
        if config is None:
            from configs.config import Config
            config = Config()
        self.config = config
        self.device = config.device
        if rvc_module is None:
            try:
                from infer.lib import rtrvc as rvc_module        # 20240604 版（含官方 RTX 50 整合包），gui_v1.py 用這個
            except ImportError:
                try:
                    from infer import rtrvc as rvc_module        # 2025 之後的版本
                except ImportError:
                    from tools import rvc_for_realtime as rvc_module  # 舊版（1006）
        self.rvc_mod = rvc_module
        self.offline = offline        # 音檔轉換用的官方整段推論（Pipeline）；None = 用到時再 import
        self.denoiser = denoiser      # 輸入降噪：denoiser(sr, n_fft) → (x[1, n], xn[1, m]) → [1, n]；None = 官方 TorchGate
        self.tg = None
        self._pipe = self._pipe_owner = None
        self.rvc = None
        self.p = dict(DEFAULTS)
        self.pth = self.index = ""
        self.ready = False

    # ---------- 模型 ----------
    def load(self, params: dict) -> dict:
        torch = self.torch
        pth = params.get("pth") or ""
        if not os.path.isfile(pth):
            raise FileNotFoundError(f"找不到模型：{pth}")
        index = params.get("index") or ""
        if index and not os.path.isfile(index):
            raise FileNotFoundError(f"找不到索引：{index}")
        self.p.update({k: v for k, v in params.items() if k in DEFAULTS})
        if not index:
            self.p["index_rate"] = 0
        self.pth, self.index = ascii_safe(pth, self.rvc_dir), ascii_safe(index, self.rvc_dir)

        self.ready = False
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        t0 = time.perf_counter()
        new = self._make_rvc()
        _shim_index(new)
        if getattr(new, "net_g", None) is None or not hasattr(new, "tgt_sr"):
            raise RuntimeError("RVC 模型載入失敗，詳細錯誤請看 RVC 伺服器視窗")
        self.rvc = new
        self.setup_buffers()
        self.warmup()
        self.ready = True
        info = self.info()
        info["load_s"] = round(time.perf_counter() - t0, 2)
        log(f"已載入 {os.path.basename(pth)}（{self.rvc.tgt_sr} Hz，輸出 {self.sr} Hz，"
            f"區塊 {self.p['block_time']}s，{info['load_s']}s）")
        return info

    def _make_rvc(self):
        """不同版本的 RVC 建構子參數不同，依參數名稱對應。"""
        import multiprocessing as mp

        cls = self.rvc_mod.RVC
        values = {
            "key": self.p["pitch"], "formant": self.p["formant"],
            "pth_path": self.pth, "index_path": self.index, "index_rate": self.p["index_rate"],
            "n_cpu": max(1, (os.cpu_count() or 2) // 2), "inp_q": mp.Queue(), "opt_q": mp.Queue(),
            "config": self.config, "last_rvc": self.rvc,
        }
        names = [n for n in inspect.signature(cls.__init__).parameters if n != "self"]
        return cls(**{n: values[n] for n in names if n in values})

    def info(self) -> dict:
        return {"sr": self.sr, "model_sr": self.rvc.tgt_sr, "block_16k": self.block16,
                "block_time": self.block_frame / self.sr, "params": dict(self.p),
                "f0methods": ["rmvpe", "pm"] if self.legacy else ["rmvpe", "fcpe", "pm"]}  # 舊版沒有 fcpe

    # ---------- 緩衝（照 realtime_gui.start_vc）----------
    def setup_buffers(self):
        torch, dev = self.torch, self.device
        from torchaudio.transforms import Resample

        self.sr = int(self.p["out_sr"] or self.rvc.tgt_sr)
        zc = self.zc = self.sr // 100
        rnd = lambda t: int(np.round(t * self.sr / zc)) * zc  # noqa: E731
        self.block_frame = max(zc, rnd(self.p["block_time"]))
        self.block16 = 160 * self.block_frame // zc
        self.crossfade_frame = rnd(self.p["crossfade_time"])
        self.sola_buffer_frame = min(self.crossfade_frame, 4 * zc)
        self.sola_search_frame = zc
        self.extra_frame = rnd(self.p["extra_time"])
        total = self.extra_frame + self.crossfade_frame + self.sola_search_frame + self.block_frame
        self.input_wav = torch.zeros(total, device=dev, dtype=torch.float32)
        self.in16 = torch.zeros(160 * total // zc, device=dev, dtype=torch.float32)
        self.sola_buffer = torch.zeros(self.sola_buffer_frame, device=dev, dtype=torch.float32)
        self.sola_den_kernel = torch.ones(1, 1, self.sola_buffer_frame, device=dev, dtype=torch.float32)
        self.skip_head = self.extra_frame // zc
        self.return_length = (self.block_frame + self.sola_buffer_frame + self.sola_search_frame) // zc
        self.fade_in_window = torch.sin(0.5 * np.pi * torch.linspace(
            0.0, 1.0, steps=self.sola_buffer_frame, device=dev, dtype=torch.float32)) ** 2
        self.fade_out_window = 1 - self.fade_in_window
        # 輸入降噪：我們收到的就是 16 kHz，直接在 16 kHz 上做（官方 GUI 先在裝置取樣率降噪再降到 16 kHz）。
        # 每塊多拿前面 2 格（20 ms）給 STFT 暖身、多拿一段交叉淡化，跟上一塊的尾巴接起來，所以會晚 cf16 個取樣
        self.cf16 = 160 * self.crossfade_frame // zc
        self.raw16 = torch.zeros_like(self.in16)          # 原始的輸入（降噪看的是它，不是降噪過的）
        self.nr_buffer = torch.zeros(self.cf16, device=dev, dtype=torch.float32)
        self.nr_fade_in = torch.sin(0.5 * np.pi * torch.linspace(
            0.0, 1.0, steps=self.cf16, device=dev, dtype=torch.float32)) ** 2
        self.nr_fade_out = 1 - self.nr_fade_in
        self.tg = None
        if self.p.get("denoise"):
            self._ensure_denoiser()
        # 舊版 tools/rvc_for_realtime.py（例如 RVC1006 整合包）：音高快取由呼叫端管理，照它自己的 gui_v1.py 準備
        self.legacy = "cache_pitch" in inspect.signature(self.rvc.infer).parameters
        if self.legacy:
            self.legacy_pitch = np.zeros(total // zc, dtype="int32")
            self.legacy_pitchf = np.zeros(total // zc, dtype="float64")
            self.valid_rate = 1 - (self.extra_frame - 1) / total
        # 我們收到的是 16 kHz，另外升到輸出取樣率給音量包絡用
        self.res_up = Resample(16000, self.sr, dtype=torch.float32).to(dev)
        self.res_out = (Resample(self.rvc.tgt_sr, self.sr, dtype=torch.float32).to(dev)
                        if self.rvc.tgt_sr != self.sr else None)
        self.reset()

    def reset(self):
        for t in (self.input_wav, self.in16, self.sola_buffer, self.raw16, self.nr_buffer):
            t.zero_()
        for name in ("cache_pitch", "cache_pitchf"):
            if hasattr(self.rvc, name):
                getattr(self.rvc, name).zero_()
        if getattr(self, "legacy", False):
            self.legacy_pitch[:] = 0
            self.legacy_pitchf[:] = 0

    def warmup(self):
        x = np.zeros(self.block16, np.float32)
        for _ in range(2):
            self.process(x)
        self.reset()

    def _ensure_denoiser(self):
        if self.tg is not None:
            return
        if self.denoiser is not None:
            self.tg = self.denoiser(16000, 4 * 160)
        else:
            from tools.torchgate import TorchGate     # 在 RVC 資料夾裡（官方 GUI 也是用它）
            self.tg = TorchGate(sr=16000, n_fft=4 * 160, prop_decrease=DENOISE_DECREASE).to(self.device)

    def _noise_ref(self):
        """底噪的參考：輸入緩衝（約 2.8 秒）切成 0.1 秒一段，拿最安靜的三分之一。
        官方 GUI 是整個緩衝都拿去當參考，裡面有講話時會把底噪估太高、連人聲一起壓（實測音節小 9 dB）；
        只拿安靜的段落，底噪一樣壓掉約 19 dB，人聲幾乎不變。完全是 0 的段落（剛開始、靜音門檻切掉的）不算；
        一直講話沒有停頓時就跟官方的做法差不多。"""
        w = NOISE_WIN
        r = self.raw16[: self.raw16.shape[0] // w * w].view(-1, w)
        e = (r * r).mean(dim=1)
        live = (e > 1e-10).nonzero().flatten()
        if live.numel() < 3:
            return self.raw16.unsqueeze(0)
        k = max(3, live.numel() // NOISE_PART)
        pick = live[self.torch.topk(e[live], k, largest=False).indices].sort().values
        return r[pick].reshape(1, -1)

    # ---------- 參數熱更新 ----------
    def set_params(self, params: dict) -> dict:
        changed_buffers = False
        for k, v in params.items():
            if k not in DEFAULTS or self.p.get(k) == v:
                continue
            if k == "index_rate" and not self.index:
                continue
            self.p[k] = v
            if k == "pitch":
                self.rvc.change_key(v)
            elif k == "formant" and hasattr(self.rvc, "change_formant"):
                self.rvc.change_formant(v)
            elif k == "denoise":
                self.p[k] = bool(v)
                if v and self.rvc is not None:
                    self._ensure_denoiser()
                    self.nr_buffer.zero_()
            elif k == "index_rate":
                self.rvc.change_index_rate(v)
                _shim_index(self.rvc)    # 從 0 調上來時會重新讀索引
            elif k in BUFFER_KEYS:
                changed_buffers = True
        if changed_buffers and self.rvc is not None:
            self.setup_buffers()
        return self.info()

    # ---------- 音檔轉換（照 WebUI「模型推理」的 vc_single，整段一次推論）----------
    def _offline(self):
        if self.offline is None:
            from infer.modules.vc.pipeline import Pipeline
            os.environ.setdefault("rmvpe_root", "assets/rmvpe")
            self.offline = types.SimpleNamespace(Pipeline=Pipeline, decode=decode_segment, uvr=self._uvr)
        return self.offline

    def _uvr(self, wav_in: str, out_dir: str) -> str:
        """UVR5（官方 WebUI「人聲伴奏分離」那套）把人聲留下來，回傳人聲 wav 的路徑。用完就釋放顯存。"""
        from infer.modules.uvr5.vr import AudioPre
        weight = os.path.join(self.rvc_dir, "assets", "uvr5_weights", UVR_MODEL + ".pth")
        if not os.path.isfile(weight):
            raise ValueError("缺少去背景聲的模型（engines\\rvc\\assets\\uvr5_weights），把整包重新解壓一次")
        pre = AudioPre(agg=UVR_AGG, model_path=weight, device=self.device, is_half=self.config.is_half)
        try:
            pre._path_audio_(wav_in, None, out_dir, "wav")
        finally:
            del pre.model
            if self.torch.cuda.is_available():
                self.torch.cuda.empty_cache()
        return os.path.join(out_dir, f"vocal_{os.path.basename(wav_in)}_{UVR_AGG}.wav")

    def _prepare(self, src: str, dst: str, params: dict) -> str:
        """剪片段、去背景聲，結果寫成 44.1 kHz wav，回傳它的路徑（之後調整音高就拿它重新轉換）。"""
        off = self._offline()
        start = max(0.0, float(params.get("start") or 0))
        end = float(params["end"]) if params.get("end") not in (None, "") else None
        if end is not None and end <= start:
            raise ValueError("結束時間要比開始時間晚")
        t0 = time.perf_counter()
        try:
            a = np.asarray(off.decode(src, PRE_SR, start, end), dtype=np.float32)
        except NoAudio as e:
            raise ValueError(str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise ValueError("讀不了這個檔案，換成 wav、mp3 或 m4a 再試") from e
        if len(a) == 0:
            raise ValueError("這段沒有聲音，開始時間是不是超過影片長度了？")
        if len(a) / PRE_SR > MAX_FILE_S:
            raise ValueError(f"太長了（{len(a) / PRE_SR / 60:.0f} 分鐘），一次最多 {MAX_FILE_S // 60} 分鐘，"
                             "填開始、結束時間只取一段")
        pre = params.get("pre") or dst + ".pre.wav"
        write_wav(pre, a, PRE_SR)
        if params.get("uvr"):
            work = dst + ".uvr"
            shutil.rmtree(work, ignore_errors=True)
            os.makedirs(work, exist_ok=True)
            try:
                vocal = off.uvr(pre, work)
                sr, v = read_wav(vocal)
            finally:
                shutil.rmtree(work, ignore_errors=True)
            if not np.abs(v).max() > 0.01:
                raise ValueError("去掉背景聲之後幾乎沒有人聲，這段可能只有音樂。關掉「去掉背景音樂」再試")
            write_wav(pre, v, sr)
            log(f"去背景聲完成：{len(v) / sr:.1f} 秒，用了 {time.perf_counter() - t0:.1f} 秒")
        return pre

    def convert(self, params: dict) -> dict:
        """把 src 音檔用目前載入的模型轉換，寫成 dst（wav）。pitch 沒給就用即時變聲目前的音高。
        直接沿用即時變聲已經載入的 HuBERT、合成器、RMVPE，不多佔顯存。
        only_pre = 只剪片段、去背景聲，寫到 pre 就結束（不用載入模型）。"""
        if params.get("only_pre"):
            src = params.get("src") or ""
            if not os.path.isfile(src):
                raise FileNotFoundError(f"找不到音檔：{src}")
            if not params.get("pre"):
                raise ValueError("沒有指定 pre")
            pre = self._prepare(src, params.get("dst") or params["pre"], params)
            return {"pre": pre}
        if not self.ready or self.rvc is None:
            raise RuntimeError("還沒載入模型")
        src, dst = params.get("src") or "", params.get("dst") or ""
        if not os.path.isfile(src):
            raise FileNotFoundError(f"找不到音檔：{src}")
        off = self._offline()
        t0 = time.perf_counter()
        pre = None
        if params.get("uvr") or params.get("start") or params.get("end") not in (None, ""):
            pre = src = self._prepare(src, dst, params)
        try:
            # 不用官方的 infer.lib.audio.load_audio：它會叫外部的 ffmpeg.exe，別人的電腦上沒有
            audio = np.asarray(off.decode(src, 16000), dtype=np.float32)
        except NoAudio as e:
            raise ValueError(str(e)) from e
        except Exception as e:  # noqa: BLE001
            log(f"讀不了音檔：{type(e).__name__}: {e}")
            raise ValueError("讀不了這個檔案，換成 wav、mp3 或 m4a 再試") from e
        seconds = len(audio) / 16000
        if seconds < 0.5 or not np.abs(audio).max() > 1e-4:
            raise ValueError("這個檔案沒有聲音，或太短（至少要 0.5 秒）")
        if seconds > MAX_FILE_S:
            raise ValueError(f"檔案太長（{seconds / 60:.0f} 分鐘），一次最多 {MAX_FILE_S // 60} 分鐘，先剪短再轉")
        peak = np.abs(audio).max() / 0.95
        if peak > 1:
            audio = audio / peak

        rvc = self.rvc
        if self._pipe_owner is not rvc:
            self._pipe = off.Pipeline(rvc.tgt_sr, self.config)
            self._pipe_owner = rvc
        if getattr(rvc, "model_rmvpe", None) is not None:   # 即時變聲已經載入過就共用
            self._pipe.model_rmvpe = rvc.model_rmvpe
        f0m = "pm" if self.p["f0method"] == "pm" else "rmvpe"  # 整段推論用最準的；fcpe 不是每版都有
        index_rate = float(self.p["index_rate"]) if self.index else 0.0
        pitch = int(params["pitch"]) if params.get("pitch") is not None else int(self.p["pitch"])
        times = [0, 0, 0]
        out = self._pipe.pipeline(
            rvc.model, rvc.net_g, 0, audio, src, times, pitch, f0m,
            self.index if index_rate else "", index_rate, rvc.if_f0, FILTER_RADIUS, rvc.tgt_sr, 0,
            float(self.p["rms_mix_rate"]), rvc.version, PROTECT, None)
        if self._pipe is not None and getattr(self._pipe, "model_rmvpe", None) is not None:
            rvc.model_rmvpe = self._pipe.model_rmvpe       # 反過來也共用，即時變聲不必再載一次
        out = np.asarray(out)
        if out.size == 0:
            raise RuntimeError("轉換結果是空的，詳細錯誤請看紀錄")
        write_wav(dst, out, rvc.tgt_sr)
        elapsed = time.perf_counter() - t0
        log(f"音檔轉換完成：{seconds:.1f} 秒的音檔，用了 {elapsed:.1f} 秒（音高 {pitch:+d}，{f0m}）")
        if pre and not params.get("pre"):
            os.remove(pre)
        return {"seconds": round(seconds, 2), "sr": rvc.tgt_sr, "elapsed": round(elapsed, 2), "pitch": pitch,
                "pre": pre if params.get("pre") else None}

    # ---------- 每個區塊（照 realtime_gui.audio_callback）----------
    def process(self, x16: np.ndarray) -> np.ndarray:
        torch, F = self.torch, self.torch.nn.functional
        B16, bf, zc = self.block16, self.block_frame, self.zc
        x = np.zeros(B16, np.float32)
        x[: min(B16, len(x16))] = x16[:B16]
        if self.p["threshold"] > -60:  # 每 10 ms 一格，太小聲的直接靜音
            frames = x.reshape(-1, 160)
            db = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) + 1e-8)
            frames[db < self.p["threshold"]] = 0
        t = torch.from_numpy(x).to(self.device)
        self.raw16[:-B16] = self.raw16[B16:].clone()
        self.raw16[-B16:] = t
        if self.p["denoise"] and self.tg is not None:
            # 只處理最新一塊（＋前面的暖身、交叉淡化）；底噪的參考用緩衝裡最安靜的那幾段（見 _noise_ref）
            cf = self.cf16
            seg = self.raw16[-(cf + B16 + 320):]
            den = self.tg(seg.unsqueeze(0), self._noise_ref())[0, 320:].clone()
            if cf:
                den[:cf] *= self.nr_fade_in
                den[:cf] += self.nr_buffer * self.nr_fade_out
                self.nr_buffer[:] = den[-cf:]
            t = den[:B16]
        self.in16[:-B16] = self.in16[B16:].clone()
        self.in16[-B16:] = t
        up = self.res_up(self.in16[-B16 - 320:])[2 * zc: 2 * zc + bf]
        self.input_wav[:-bf] = self.input_wav[bf:].clone()
        self.input_wav[-up.shape[0]:] = up

        if self.legacy:
            f0m = "rmvpe" if self.p["f0method"] == "fcpe" else self.p["f0method"]   # 舊版沒有 fcpe
            f0n = B16 + 800
            if f0m == "rmvpe":
                f0n = 5120 * ((f0n - 1) // 5120 + 1) - 160
            out = self.rvc.infer(self.in16, self.in16[-f0n:].cpu().numpy(), B16, self.valid_rate,
                                 self.legacy_pitch, self.legacy_pitchf, f0m)
            infer_wav = out[-(self.return_length * self.rvc.tgt_sr // 100):]
        else:
            infer_wav = self.rvc.infer(self.in16, B16, self.skip_head, self.return_length, self.p["f0method"])
        if self.res_out is not None:
            infer_wav = self.res_out(infer_wav)

        if self.p["rms_mix_rate"] < 1:  # 音量包絡跟隨輸入
            import librosa

            inp = self.input_wav[self.extra_frame:]
            rms1 = torch.from_numpy(librosa.feature.rms(
                y=inp[: infer_wav.shape[0]].cpu().numpy(), frame_length=4 * zc, hop_length=zc)).to(self.device)
            rms1 = F.interpolate(rms1.unsqueeze(0), size=infer_wav.shape[0] + 1,
                                 mode="linear", align_corners=True)[0, 0, :-1]
            rms2 = torch.from_numpy(librosa.feature.rms(
                y=infer_wav.cpu().numpy(), frame_length=4 * zc, hop_length=zc)).to(self.device)
            rms2 = F.interpolate(rms2.unsqueeze(0), size=infer_wav.shape[0] + 1,
                                 mode="linear", align_corners=True)[0, 0, :-1]
            rms2 = torch.clamp(rms2, min=1e-3)
            infer_wav = infer_wav * torch.pow(rms1 / rms2, 1.0 - self.p["rms_mix_rate"])

        # SOLA：在搜尋範圍內找跟上一塊尾巴最吻合的位置，再交叉淡化
        conv_input = infer_wav[None, None, : self.sola_buffer_frame + self.sola_search_frame]
        cor_nom = F.conv1d(conv_input, self.sola_buffer[None, None, :])
        cor_den = torch.sqrt(F.conv1d(conv_input ** 2, self.sola_den_kernel) + 1e-8)
        sola_offset = int(torch.argmax(cor_nom[0, 0] / cor_den[0, 0]))
        infer_wav = infer_wav[sola_offset:].clone()
        infer_wav[: self.sola_buffer_frame] *= self.fade_in_window
        infer_wav[: self.sola_buffer_frame] += self.sola_buffer * self.fade_out_window
        self.sola_buffer[:] = infer_wav[bf: bf + self.sola_buffer_frame]
        return infer_wav[:bf].float().cpu().numpy()


def handle_client(conn: socket.socket, engine: Engine):
    stats_t, stats_n = 0.0, 0
    if engine.ready:
        engine.reset()
    while True:
        kind, payload = recv_frame(conn)
        if kind == AUDIO:
            if not engine.ready:
                continue
            t0 = time.perf_counter()
            out = engine.process(decode_audio(payload))
            send_audio(conn, out)
            stats_t += time.perf_counter() - t0
            stats_n += 1
            if stats_n >= 20:
                ms = 1000 * stats_t / stats_n
                send_json(conn, {"event": "stats", "infer_ms": round(ms, 1),
                                 "budget_ms": round(1000 * engine.block_frame / engine.sr, 1)})
                stats_t, stats_n = 0.0, 0
        elif kind == JSON:
            msg = decode_json(payload)
            rid, cmd = msg.get("id"), msg.get("cmd")
            try:
                if cmd == "load":
                    result = engine.load(msg.get("params", {}))
                elif cmd == "set":
                    if engine.rvc is None:
                        raise RuntimeError("還沒載入模型")
                    result = engine.set_params(msg.get("params", {}))
                elif cmd == "convert":
                    result = engine.convert(msg.get("params", {}))
                elif cmd == "reset":
                    if engine.rvc is not None:
                        engine.reset()
                    result = {}
                elif cmd == "ping":
                    result = {"ready": engine.ready, "pth": engine.pth}
                else:
                    raise ValueError(f"未知指令：{cmd}")
                send_json(conn, {"id": rid, "ok": True, "result": result})
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                send_json(conn, {"id": rid, "ok": False, "error": f"{e.__class__.__name__}: {e}"})


def serve(engine: Engine, host: str, port: int):
    """一次服務一個 voice-clone-live。新連線進來就關掉舊的
    （voice-clone-live 當掉或重開時，舊連線可能沒正常關閉）。"""
    import threading

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(4)
    log(f"RVC 橋接伺服器就緒：{host}:{port}（裝置 {engine.device}）")
    lock = threading.Lock()   # Engine 同一時間只給一個連線用
    current: list[socket.socket] = []

    def run(conn, addr):
        with lock:
            log(f"voice-clone-live 已連線 {addr}")
            try:
                handle_client(conn, engine)
            except (ConnectionError, OSError):
                log("連線結束")
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            finally:
                conn.close()

    while True:
        conn, addr = srv.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        for old in current:
            try:
                old.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            old.close()
        current[:] = [conn]
        threading.Thread(target=run, args=(conn, addr), daemon=True).start()


_own_job = None


def bind_children_to_self():
    """把自己放進一個新的 Windows Job Object（關閉時結束裡面所有行程），之後開的子行程都會在裡面。

    RVC 1006 版的 tools/rvc_for_realtime.py 一 import 就 multiprocessing.Manager()，多開一個管理用的子行程
    （只有 harvest 音高偵測用得到，我們沒提供）。這個伺服器被強制結束時，那個子行程不會跟著結束，
    會一直留在背景（實際遇過：開發時直接開伺服器測試，留下好幾個）。放進 Job 之後，這個行程不管怎麼結束，
    Windows 都會收掉 Job handle、一起結束裡面的子行程。主程式本來就有自己的 Job（app/engines.py），
    Windows 8 以後可以巢狀，兩層都有效。"""
    global _own_job
    if sys.platform != "win32" or _own_job is not None:
        return
    import ctypes
    from ctypes import wintypes

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class IO(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                     "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class EXTENDED(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    h = k32.CreateJobObjectW(None, None)          # handle 不會被子行程繼承，只有這個行程拿著
    info = EXTENDED()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (h and k32.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info))
            and k32.AssignProcessToJobObject(h, k32.GetCurrentProcess())):
        _own_job = h
    else:
        log(f"（沒辦法設定子行程跟著結束，錯誤碼 {ctypes.get_last_error()}，不影響使用）")


def main():
    bind_children_to_self()        # 一定要在 import RVC（會開子行程）之前
    ap = argparse.ArgumentParser()
    ap.add_argument("--rvc-dir", required=True, help="RVC WebUI 資料夾")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9890)
    args = ap.parse_args()

    rvc_dir = os.path.abspath(args.rvc_dir)
    if not os.path.isdir(os.path.join(rvc_dir, "configs")):
        sys.exit(f"{rvc_dir} 看起來不是 RVC WebUI 資料夾（找不到 configs/）")
    os.chdir(rvc_dir)              # RVC 用相對路徑找 hubert / rmvpe 模型
    sys.path.insert(0, rvc_dir)
    sys.argv = [sys.argv[0]]       # RVC 的 Config 會解析命令列參數
    os.environ.setdefault("OMP_NUM_THREADS", "4")
    log("載入 RVC 環境…")
    serve(Engine(rvc_dir), args.host, args.port)


if __name__ == "__main__":
    main()
