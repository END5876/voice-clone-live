"""設定檔模型：讀 config.yaml 並用 pydantic 驗證。"""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


class AppCfg(BaseModel):
    default_mode: Literal["clone", "rvc"] = "rvc"
    web_host: str = "127.0.0.1"
    web_port: int = 8765
    open_browser: bool = True


class RVCCfg(BaseModel):
    host: str = "127.0.0.1"
    port: int = 9890
    block_time: float = 0.25
    crossfade_time: float = 0.05
    extra_time: float = 2.5
    f0method: Literal["rmvpe", "fcpe", "pm"] = "rmvpe"
    threshold: float = -60
    rms_mix_rate: float = 0.0
    denoise: bool = False                     # 輸入降噪（TorchGate）：介面上的開關，存在 prefs.json


class AudioCfg(BaseModel):
    input_device: str | int | None = None
    output_device: str | int | None = "auto"     # auto = 自動找 VB-Cable
    monitor_device: str | int | None = None
    monitor_volume: float = 0.6
    sample_rate: int = 16000


class SegmenterCfg(BaseModel):
    mode: Literal["ptt", "vad"] = "ptt"
    ptt_key: str = "caps lock"
    vad_threshold: float = 0.5
    vad_silence_ms: int = 400
    min_utterance_s: float = 0.4
    max_utterance_s: float = 15


class STTCfg(BaseModel):
    model: str = "large-v3-turbo"
    model_dir: str = "models/whisper"          # 模型放在專案裡，整包搬到別台電腦不用重新下載
    device: str = "cuda"
    compute_type: str = "float16"
    language: str | None = "zh"
    beam_size: int = 1
    initial_prompt: str | None = None
    no_speech_prob_max: float = 0.6
    avg_logprob_min: float = -1.0
    # 幻覺防線（見 app/stt.py）
    vad_filter: bool = True                    # 先用 VAD 確認有人聲才送 Whisper
    speech_threshold: float = 0.5              # VAD 判斷是人聲的門檻，越高越嚴格
    min_speech_s: float = 0.3                  # 人聲少於這麼多秒就略過
    compression_ratio_max: float = 2.4         # Whisper 段落壓縮比超過就丟掉（重複同一句）
    max_units_per_s: float = 9.0               # 每秒最多幾個字（中日韓一字一單位、英文一詞一單位）
    hallucination_blacklist: list[str] = Field(default_factory=list)   # 額外的黑名單：出現就整句略過


class RewriteCfg(BaseModel):
    enabled: bool = False
    base_url: str = "http://127.0.0.1:11434/v1"
    model: str = "qwen2.5:7b-instruct"
    timeout_s: float = 1.5
    max_tokens: int = 120


class TTSCfg(BaseModel):
    base_url: str = "http://127.0.0.1:9880"
    text_lang: str = "zh"
    to_simplified: bool = True
    streaming_mode: int = 3
    min_chunk_length: int = 16
    overlap_length: int = 2
    text_split_method: str = "cut5"
    speed_factor: float = 1.0
    top_k: int = 15
    temperature: float = 1.0
    base_gpt_weights: str | None = None
    base_sovits_weights: str | None = None


class VoicesCfg(BaseModel):
    dir: str = "voices"
    default: str | None = None


class HotkeysCfg(BaseModel):
    cancel: str = "esc"
    toggle_rewrite: str = "f12"
    next_voice: str = "f9"
    toggle_mode: str = "f10"
    toggle_raw: str = "ctrl+f12"


class EnginesCfg(BaseModel):
    autostart: bool = True                     # 用到時自動啟動 engines/ 底下的 GPT-SoVITS / RVC
    gpt_sovits_dir: str = "engines/gpt-sovits"
    rvc_dir: str = "engines/rvc"
    start_timeout_s: float = 240


class PipelineCfg(BaseModel):
    max_pending: int = 3
    log_dir: str = "logs"


class Config(BaseModel):
    app: AppCfg = AppCfg()
    rvc: RVCCfg = RVCCfg()
    audio: AudioCfg = AudioCfg()
    segmenter: SegmenterCfg = SegmenterCfg()
    stt: STTCfg = STTCfg()
    rewrite: RewriteCfg = RewriteCfg()
    tts: TTSCfg = TTSCfg()
    voices: VoicesCfg = VoicesCfg()
    hotkeys: HotkeysCfg = HotkeysCfg()
    engines: EnginesCfg = EnginesCfg()
    pipeline: PipelineCfg = PipelineCfg()

    @classmethod
    def load(cls, path: str | Path = "config.yaml") -> "Config":
        path = Path(path)
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
        return cls.model_validate(data or {})
