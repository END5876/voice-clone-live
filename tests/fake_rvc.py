"""假的 RVC 模組：infer() 不變聲，直接回傳對應時間段的原音（升到模型取樣率）。
用來驗證 rvc_server 的緩衝、對齊與 SOLA 交叉淡化，不需要真的模型。"""
import types

import torch
from torchaudio.transforms import Resample


class RVC:
    # 參數名稱跟新版 infer/rtrvc.py 一樣
    def __init__(self, key, formant, pth_path, index_path, index_rate, config, last_rvc=None):
        self.f0_up_key, self.formant_shift, self.index_rate = key, formant, index_rate
        self.pth_path, self.index_path, self.config = pth_path, index_path, config
        self.tgt_sr = 40000
        self.net_g = object()
        self.model, self.if_f0, self.version = object(), 1, "v2"
        self.cache_pitch = torch.zeros(1024, dtype=torch.long)
        self.cache_pitchf = torch.zeros(1024)
        self._up = Resample(16000, self.tgt_sr)
        self.calls = 0

    def change_key(self, k):
        self.f0_up_key = k

    def change_formant(self, f):
        self.formant_shift = f

    def change_index_rate(self, r):
        self.index_rate = r

    def infer(self, input_wav, block_frame_16k, skip_head, return_length, f0method):
        self.calls += 1
        seg = input_wav[skip_head * 160:(skip_head + return_length) * 160]
        out = self._up(seg)
        return out[: return_length * self.tgt_sr // 100]


module = types.SimpleNamespace(RVC=RVC)
config = types.SimpleNamespace(device=torch.device("cpu"), is_half=False)


class LegacyRVC:
    """舊版 tools/rvc_for_realtime.py 的介面（RVC1006 整合包）：呼叫端管理音高快取，回傳最後 rate 比例的音訊。"""
    def __init__(self, key, pth_path, index_path, index_rate, n_cpu, inp_q, opt_q, config, last_rvc=None):
        self.f0_up_key, self.index_rate, self.config = key, index_rate, config
        self.tgt_sr = 40000
        self.net_g = object()
        self._up = Resample(16000, self.tgt_sr)
        self.f0_methods = []

    def change_key(self, k):
        self.f0_up_key = k

    def change_index_rate(self, r):
        self.index_rate = r

    def infer(self, feats, indata, block_frame_16k, rate, cache_pitch, cache_pitchf, f0method):
        assert cache_pitch.dtype.name == "int32" and cache_pitchf.dtype.name == "float64"
        assert len(indata) >= block_frame_16k
        self.f0_methods.append(f0method)
        keep = int(round(rate * feats.shape[0]))
        return self._up(feats[-keep:])


legacy_module = types.SimpleNamespace(RVC=LegacyRVC)


# ---------- 音檔轉換（官方整段推論 infer/modules/vc/pipeline.py）的假版本 ----------
def _load_audio(path, sr):
    """只讀單聲道 16-bit wav，用線性內插換取樣率。"""
    import wave

    import numpy as np
    with wave.open(str(path), "rb") as w:
        assert w.getnchannels() == 1
        src_sr = w.getframerate()
        a = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768
    if src_sr != sr:
        n = int(round(len(a) * sr / src_sr))
        a = np.interp(np.arange(n) * src_sr / sr, np.arange(len(a)), a).astype(np.float32)
    return a


def _decode(path, sr, start=0.0, end=None):
    """假的 decode_segment：整段讀進來再切。"""
    a = _load_audio(path, sr)
    a = a[int(round(start * sr)):]
    return a[:int(round((end - start) * sr))] if end is not None else a


uvr_calls = []


def _uvr(wav_in, out_dir):
    """假的 UVR5：「人聲」= 原音的一半音量，檔名照官方的規則。"""
    import os
    import wave

    import numpy as np
    uvr_calls.append(wav_in)
    with wave.open(wav_in, "rb") as w:
        sr = w.getframerate()
        a = np.frombuffer(w.readframes(w.getnframes()), "<i2") // 2
    out = os.path.join(out_dir, f"vocal_{os.path.basename(wav_in)}_10.wav")
    with wave.open(out, "wb") as w:      # 跟官方一樣寫成立體聲
        w.setnchannels(2), w.setsampwidth(2), w.setframerate(sr)
        w.writeframes(np.repeat(a, 2).astype("<i2").tobytes())
    return out


class Pipeline:
    """不變聲：把音訊升到模型取樣率、轉成 int16 回傳（跟真的一樣），並記下收到的參數。"""
    last_args = None

    def __init__(self, tgt_sr, config):
        self.tgt_sr = tgt_sr

    def pipeline(self, model, net_g, sid, audio, input_audio_path, times, f0_up_key, f0_method, file_index,
                 index_rate, if_f0, filter_radius, tgt_sr, resample_sr, rms_mix_rate, version, protect, f0_file=None):
        Pipeline.last_args = {"src": input_audio_path, "pitch": f0_up_key, "f0_method": f0_method, "index": file_index,
                              "index_rate": index_rate, "rms_mix_rate": rms_mix_rate, "protect": protect}
        out = Resample(16000, tgt_sr)(torch.from_numpy(audio)).numpy()
        return (out * 32767).astype("int16")


offline = types.SimpleNamespace(Pipeline=Pipeline, decode=_decode, uvr=_uvr)


class Gate:
    """假的輸入降噪（代替官方 TorchGate）：整段乘上 gain，記下收到的形狀。"""
    made = []

    def __init__(self, sr, n_fft, gain=1.0):
        self.sr, self.n_fft, self.gain, self.calls = sr, n_fft, gain, []
        Gate.made.append(self)

    def __call__(self, x, xn):
        self.calls.append((tuple(x.shape), tuple(xn.shape)))
        return x * self.gain


def denoiser(sr, n_fft):
    return Gate(sr, n_fft)
