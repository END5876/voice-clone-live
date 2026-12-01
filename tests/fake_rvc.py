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
