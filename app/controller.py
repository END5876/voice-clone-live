"""控制中心：兩種模式共用麥克風與播放器，由這裡決定音訊往哪送，並把狀態推給網頁介面。

  clone（語音克隆）：麥克風 → Segmenter → Whisper →（LLM 整理句子）→ GPT-SoVITS → 播放
  rvc  （即時變聲）：麥克風 → RVC 橋接伺服器 → 播放
  另外「轉換音檔」：使用者上傳的音檔 → RVC 橋接伺服器整段推論 → 存成音效板的一顆按鈕
  音效板：按下按鈕 → player.play_fx() 混進送到 Discord 的輸出（兩種模式都能用）
  原始聲音（raw）：不套任何變聲，另一路麥克風（輸出的取樣率）直接送到 VB-Cable；兩種模式都能開，
    開著時麥克風不送進語音克隆／即時變聲，選任何一個聲音就關掉
  輸出方式「存成音檔」（output = "file"）：不播放，產生的聲音存進 data/takes 給使用者下載
    clone：每一句（講的或打字的）不串流、整段合成 → 存檔
    rvc  ：按著錄一段（Segmenter 強制按住說話，最長 RECORD_MAX_S）→ RVC 整段推論 → 存檔（留著原始錄音）
"""
from __future__ import annotations

import collections
import json
import queue
import re
import shutil
import threading
import time
import traceback
from pathlib import Path

import numpy as np

from .pipeline import Pipeline
from .segmenter import Segmenter

MODES = ("clone", "rvc")
MODE_NAMES = {"clone": "語音克隆", "rvc": "即時變聲"}
NO_CLONE = "這個版本只有即時變聲，沒有語音克隆"
RVC_VOICE_KEYS = {"pitch", "formant", "index_rate"}


def clamp_pitch(pitch) -> int | None:
    """音效的音高夾在 ±24；None（照聲音的設定）照樣回傳 None。"""
    return None if pitch is None else max(-24, min(24, int(pitch)))

RVC_GLOBAL_KEYS = {"f0method", "threshold", "rms_mix_rate", "block_time"}
# 說的語言：同時決定 Whisper 辨識語言與 GPT-SoVITS 的 text_lang（zh、ja 在 GPT-SoVITS 裡可以夾英文）
LANGUAGES = ("zh", "en", "ja", "ko", "yue", "auto")
GLOBAL_HOTKEYS = ("ptt_key", "toggle_mode", "next_voice", "toggle_raw", "cancel", "toggle_rewrite")   # 介面上的順序
OUTPUTS = ("live", "file")     # 即時播放 / 存成音檔
RECORD_MAX_S = 600             # 即時變聲「存成音檔」一段最長 10 分鐘
UVR_MODEL = "HP5_only_main_vocal"   # 去背景聲用的 UVR5 模型（跟 rvc_bridge/rvc_server.py 的同名常數一致）


def parse_time(v, label: str = "時間") -> float | None:
    """新增音效的片段時間：接受秒數（"75"、"7.5"）或「分:秒」「時:分:秒」（"1:15"、"1:02:03"）。空的回傳 None。"""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, (int, float)):
        sec = float(v)
    else:
        parts = v.strip().replace("：", ":").split(":")
        try:
            if len(parts) > 3 or any(not p.strip() for p in parts):
                raise ValueError
            sec = 0.0
            for p in parts:
                sec = sec * 60 + float(p)
        except ValueError:
            raise ValueError(f"{label}看不懂，寫成 1:23 或 83（秒）") from None
    if sec < 0 or sec != sec:
        raise ValueError(f"{label}不能是負的")
    return sec


def read_prefs(path) -> dict:
    """data/prefs.json：介面上選的裝置與監聽設定。main.py 啟動時先讀，用來開對的裝置。"""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return {}


class Controller:
    def __init__(self, cfg, voices, player, *, stt_factory, tts, rvc_factory, rewriter=None, emit=None,
                 engines=None, prefs_path=None, sounds=None, takes=None, clone_available=True):
        self.cfg, self.voices, self.player = cfg, voices, player
        self.clone_available = clone_available     # False =「只有即時變聲」的打包版（沒有 engines/gpt-sovits）
        self.prefs_path = Path(prefs_path) if prefs_path else None   # 介面上的個人偏好（裝置、監聽）
        self.capture = None                        # main.py 設定；換麥克風用
        self.engines = engines or {}               # {"gsv": Engine, "rvc": Engine}，沒有就走手動 .bat
        self.on_voices_changed = None              # main.py 用來重新註冊快捷鍵
        self.on_hotkeys_changed = None             # 介面上改了快捷鍵時，main.py 全部重新註冊
        self._hotkeys_paused_until = 0.0           # 介面上正在錄新的快捷鍵時暫停，不然按下去就觸發了
        self._voice_lock = threading.RLock()
        self.stt_factory, self.tts, self.rewriter = stt_factory, tts, rewriter
        self._emit_cb = emit or (lambda ev: None)
        self.mode: str | None = None
        self.status = "idle"
        self.rewrite_checking = False   # AI 整理句子：正在確認 Ollama
        self.rewrite_error = ""         # 上次打不開的原因，顯示在開關下面
        self.cable_installed: bool | None = None    # main.py 啟動時查；None = 不知道（測試環境）
        self.cable_test = {"state": "", "text": ""} # 「測試」按鈕：running / ok / fail
        self.updater = None                         # main.py 設定（app/update.Updater）；None = 測試環境
        self.gpu: dict = {}                         # main.py 啟動時查（app/gpu.check）；空的 = 不知道（測試環境）
        self.cable_probe = None                     # 測試時換成假的；None = audio_io.cable_loopback
        self.setup_done = False                     # 第一次使用的設定引導做完了沒（存在 prefs.json）
        self.preview_factory = None                 # 「試一句」的播放裝置；None = player.OneOff，測試時換成假的
        self._preview_out = None
        self.sounds = sounds                        # 音效板（app/sounds.SoundBank）；None = 不存
        self.fx_playing: str | None = None          # 正在播的音效 id
        self.takes = takes                          # 「存成音檔」產生的檔案（SoundBank，data/takes）；None = 不存
        self.output = "live"                        # live = 即時播放、file = 存成音檔（不記住，重開回到即時播放）
        self.takes_pending = 0                      # 錄好、還在轉換的段數
        self.raw = False                            # 原始聲音：麥克風原音直接送出去（不記住，重開回到變聲）
        self._raw = None                            # 開著時的收音串流（audio_io.Passthrough）
        self.passthrough_factory = None             # 測試時換成假的；None = audio_io.Passthrough
        self._dev_lock = threading.RLock()          # 換裝置、插拔後重新打開裝置，一次一個
        self.devices_rev = 0                        # 裝置清單變了就加一，前端看到不一樣就重新抓清單
        self.pa_reinit = None                       # 測試時換成假的；None = audio_io.reinit_portaudio
        self._fx_token = 0
        self.convert_state: dict = {}               # 轉換音檔：state = running / done / fail，結果檔在 "path"
        self._convert_seq = 0
        self._source: Path | None = None             # 網址下載好（或上傳好）、等裁剪的音檔
        self.draft: dict | None = None               # 新增音效的草稿：轉好幾個聲音版本、試聽，按「加入」才存進音效板
        self._draft_lock = threading.RLock()
        self._draft_seq = 0
        self.backends = {"stt": "unloaded", "gsv": "unknown", "rvc": "unknown"}
        self.logs: collections.deque[dict] = collections.deque(maxlen=150)
        self.rvc_stats: dict = {}
        self.level = 0.0
        self.pipeline: Pipeline | None = None
        self.seg_frames: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=300)
        self.segmenter = Segmenter(cfg.segmenter, self.seg_frames, None, on_utterance=self._on_utterance,
                                   sample_rate=cfg.audio.sample_rate, on_state=self._on_recording,
                                   on_error=self._on_segmenter_error)
        self._recording = False
        self.rvc = rvc_factory(on_audio=self._on_rvc_audio, on_event=self._on_rvc_event)
        self._jobs: "queue.Queue" = queue.Queue()
        threading.Thread(target=self._job_worker, name="controller-jobs", daemon=True).start()
        threading.Thread(target=self._level_loop, name="level", daemon=True).start()
        if cfg.rewrite.enabled and rewriter is not None:   # config.yaml 預設打開也要先確認
            cfg.rewrite.enabled = False
            self.set_rewrite(True)

    # ================= 事件 =================
    def emit(self, ev: dict):
        if ev.get("type") == "log":
            ev.setdefault("ts", time.time())
            self.logs.append(ev)
        elif ev.get("type") == "status":
            self.status = ev["status"]
        elif ev.get("type") == "rvc_stats":
            self.rvc_stats = ev
        try:
            self._emit_cb(ev)
        except Exception:  # noqa: BLE001
            traceback.print_exc()

    def log(self, kind: str, text: str, **extra):
        self.emit({"type": "log", "kind": kind, "text": text, **extra})

    def push_state(self):
        self.emit(self.snapshot())

    def set_status(self, status: str):
        if status != self.status:
            self.emit({"type": "status", "status": status})

    def snapshot(self) -> dict:
        c, v = self.cfg, self.voices.current
        vr = v.rvc if v else {}
        return {
            "type": "state",
            "mode": self.mode,
            "clone_available": self.clone_available,
            "raw": self.raw,
            "status": self.status,
            "setup_done": self.setup_done,
            "voice": self.voices.current_key,
            "voices": [x.summary() for x in self.voices.voices.values()],
            "voice_problems": [{"key": k, "text": t} for k, t in self.voices.problems.items()],
            "backends": dict(self.backends),
            "engines": {k: k in self.engines for k in ("gsv", "rvc")},   # 引擎資料夾在不在（決定提示怎麼寫）
            "tools": self.tool_status(),
            "rvc_info": {k: self.rvc.info.get(k) for k in ("sr", "model_sr", "block_time", "f0methods")} if self.rvc.info else {},
            "rvc_stats": self.rvc_stats,
            "settings": {
                "segmenter_mode": c.segmenter.mode,
                "ptt_key": c.segmenter.ptt_key,
                "vad_silence_ms": c.segmenter.vad_silence_ms,
                "rewrite": self.rewrite_on or self.rewrite_checking,
                "rewrite_available": self.rewriter is not None,
                "rewrite_checking": self.rewrite_checking,
                "rewrite_error": self.rewrite_error,
                "streaming_mode": c.tts.streaming_mode,
                "min_chunk_length": c.tts.min_chunk_length,
                "speed_factor": c.tts.speed_factor,
                "language": c.tts.text_lang if c.tts.text_lang in LANGUAGES else "auto",
                "pitch": vr.get("pitch", 0),
                "formant": vr.get("formant", 0.0),
                "index_rate": vr.get("index_rate", 0.5),
                "f0method": c.rvc.f0method,
                "threshold": c.rvc.threshold,
                "rms_mix_rate": c.rvc.rms_mix_rate,
                "block_time": c.rvc.block_time,
                "output": self.output,
                "monitor": getattr(self.player, "monitor", None) is not None,
                "monitor_volume": getattr(self.player, "monitor_volume", 0.6),
                "main_volume": getattr(self.player, "main_volume", 1.0),
                "auto_level": getattr(self.player, "auto_level", True),
                "input_device": (getattr(self.capture, "choice", None) or "") if self.capture else "",
                "output_device": getattr(self.player, "output_choice", "auto") or "auto",
                "monitor_device": getattr(self.player, "monitor_device", "default") or "default",
            },
            "devices_rev": self.devices_rev,
            "device_names": {   # 實際開到的裝置（選「系統預設」時看得到是哪個）
                "input": getattr(self.capture, "name", ""),
                "output": getattr(getattr(self.player, "main", None), "name", ""),
                "monitor": getattr(getattr(self.player, "monitor", None), "name", ""),
            },
            "cable": {
                "installed": self.cable_installed,
                "bundled": self._cable_bundled(),
                "output_is_cable": self._output_is_cable(),
                "discord_label": self._discord_label(),
                "test": dict(self.cable_test),
            },
            "gpu": dict(self.gpu),
            "update": self.updater.snapshot() if self.updater else {},
            "hotkeys": self.global_hotkeys(),
            "convert": dict(self.convert_state),
            "draft": self.draft_view(),
            "sounds": self.sounds.summary() if self.sounds else [],
            "fx_playing": self.fx_playing,
            "fx_pos": round(self.player.fx_pos, 2) if self.fx_playing else 0,   # 播到第幾秒（前端自己往下數）
            "takes": self.takes.summary() if self.takes else [],
            "takes_pending": self.takes_pending,
            "logs": list(self.logs)[-60:],
        }

    # ================= 音訊分流 =================
    def run_dispatcher(self, frames: "queue.Queue[np.ndarray]"):
        threading.Thread(target=self._dispatch_loop, args=(frames,), name="dispatcher", daemon=True).start()

    def _dispatch_loop(self, frames):
        while True:
            self.feed(frames.get())

    def feed(self, frame: np.ndarray):
        rms = float(np.sqrt(np.mean(frame * frame))) if len(frame) else 0.0
        self.level = max(rms, self.level * 0.85)
        if self.raw:
            return      # 原始聲音：另一路收音直接送出去，這裡只更新音量表
        if self.mode == "clone" and self.pipeline is not None:
            try:
                self.seg_frames.put_nowait(frame)
            except queue.Full:
                pass
        elif self.mode == "rvc":
            if self.output == "file":
                try:
                    self.seg_frames.put_nowait(frame)
                except queue.Full:
                    pass
            else:
                self.rvc.feed(frame)

    def _level_loop(self):
        while True:
            time.sleep(0.1)
            self.emit({"type": "level", "in": round(min(1.0, self.level * 4), 3)})
            self.level *= 0.7

    # ================= 背景工作（連線、載入模型）依序執行 =================
    def _job_worker(self):
        while True:
            fn, args = self._jobs.get()
            try:
                fn(*args)
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                self.log("error", f"{e}")
            finally:
                self.push_state()

    def _job(self, fn, *args):
        self._jobs.put((fn, args))

    def wait_idle(self, timeout: float = 10):
        """測試用：等背景工作做完。"""
        done = threading.Event()
        self._job(done.set)
        return done.wait(timeout)

    # ================= 模式 =================
    def set_mode(self, mode: str):
        if mode not in MODES:
            raise ValueError(f"未知模式：{mode}")
        if mode == "clone" and not self.clone_available:
            raise ValueError(NO_CLONE)
        if mode == self.mode:
            return
        self.player.clear()
        if self.pipeline:
            self.pipeline.cancel_current(quiet=True)
        self.segmenter.ui_pressed.clear()
        self.mode = mode
        self._reset_level()
        self._apply_output()
        self._pick_voice_for(mode)
        self.log("info", f"切換到「{MODE_NAMES[mode]}」模式")
        self.set_status("loading")
        self.push_state()
        self._job(self._activate, mode)

    def _pick_voice_for(self, mode: str):
        cur = self.voices.current
        if cur and cur.supports(mode):
            return
        alt = self.voices.first_supporting(mode)
        if alt:
            self.voices.select(alt.key)
            if cur:
                self.log("info", f"{cur.name} 沒有{MODE_NAMES[mode]}素材，改用 {alt.name}")

    def toggle_mode(self):
        if not self.clone_available:
            raise ValueError(NO_CLONE)
        self.set_mode("rvc" if self.mode == "clone" else "clone")

    def reconnect(self):
        if self.mode == "rvc":
            self.rvc.close()
            self.rvc.loaded_key = None
        elif self.mode == "clone":
            self.backends["gsv"] = "unknown"
        self.set_status("loading")
        self._job(self._activate, self.mode)

    def _activate(self, mode: str):
        try:
            if mode == "clone":
                self._activate_clone()
            else:
                self._activate_rvc()
        finally:
            if self.mode == mode and self.status == "loading":
                self.set_status("error" if self._mode_broken(mode) else self._idle_status())

    def _mode_broken(self, mode):
        if mode == "clone":
            return self.pipeline is None or self.backends["gsv"] != "ready"
        return self.backends["rvc"] != "ready"

    def _idle_status(self):
        return "converting" if self.mode == "rvc" and self.output == "live" else "idle"

    # ================= 輸出方式：即時播放 / 存成音檔 =================
    def _apply_output(self):
        """即時變聲的「存成音檔」要用斷句器錄音：一律按著錄、可以錄比較長。"""
        rec = self.mode == "rvc" and self.output == "file"
        self.segmenter.force_ptt = rec
        self.segmenter.max_s = RECORD_MAX_S if rec else None
        if rec:
            self.segmenter.start()

    def set_output(self, out: str):
        if out not in OUTPUTS:
            raise ValueError("輸出方式只能是 live 或 file")
        if out == self.output:
            return
        if out == "file" and self.takes is None:
            raise ValueError("存成音檔沒有啟用")
        if out == "file" and self.raw:
            self.set_raw(False, quiet=True)     # 存成音檔要有變聲，原始聲音沒有東西可以存
        self.output = out
        self.segmenter.ui_pressed.clear()
        if self.pipeline:
            self.pipeline.cancel_current(quiet=True)
        self.player.clear()
        self._apply_output()
        if out == "file":
            self.log("info", "改成存成音檔：產生的聲音不會送到 Discord，存在「音檔」可以下載")
        else:
            self.log("info", "改回即時播放")
            if self.mode == "rvc" and self.rvc.ready:
                self._job(self.rvc.reset)        # 丟掉錄音前累積的半個區塊
        if self.status not in ("loading", "error"):
            self.set_status(self._idle_status())

    def _ensure_engine(self, key: str):
        """需要的引擎沒在跑就自動啟動並等它好（第一次載入模型要幾十秒）。"""
        eng = self.engines.get(key)
        if eng is None or eng.ready:
            return
        if eng.start():
            self.backends[key] = "starting"
            self.log("info", f"正在啟動 {eng.label}，第一次要等 20–60 秒")
            self.push_state()
        try:
            eng.wait_ready(self.cfg.engines.start_timeout_s)
        except RuntimeError:
            self.backends[key] = "down"
            raise
        self.log("info", f"{eng.label} 已啟動")

    def _engine_hint(self, key: str) -> str:
        """連不上引擎時告訴使用者怎麼辦（使用者拿到的是打包版，不叫他們執行 .bat）。"""
        if key in self.engines:
            return "按重新連線再試一次"
        folder = self.cfg.engines.gpt_sovits_dir if key == "gsv" else self.cfg.engines.rvc_dir
        return f"找不到引擎資料夾 {folder}，整包重新解壓一次再打開"

    def _activate_clone(self):
        v = self.voices.current
        # 1) GPT-SoVITS
        if self.backends["gsv"] != "ready":
            self._ensure_engine("gsv")
            self.backends["gsv"] = "connecting"
            self.push_state()
            if not self.tts.ping():
                self.backends["gsv"] = "down"
                raise RuntimeError(f"連不到 GPT-SoVITS（{self.cfg.tts.base_url}），{self._engine_hint('gsv')}")
            self.backends["gsv"] = "ready"
        if v and v.has_gsv:
            if self.pipeline:
                self.pipeline.set_voice(v)
            else:
                self.tts.set_voice(v)
                # GPT-SoVITS 剛啟動時第一句要 5 秒以上（CUDA 暖機），先在背景唸一句丟掉，使用者第一次講話才不會以為壞了
                try:
                    self.tts.synth("你好。")
                except Exception as e:  # noqa: BLE001
                    print(f"[TTS] 暖機失敗（不影響使用）：{e}", flush=True)
        # 2) Whisper（第一次切到這個模式才載入，比較吃顯存）
        if self.pipeline is None:
            self.backends["stt"] = "loading"
            self.push_state()
            try:
                stt = self.stt_factory()
                if hasattr(stt, "warmup"):
                    stt.warmup()
            except Exception:
                self.backends["stt"] = "error"
                raise
            self.backends["stt"] = "ready"
            self.pipeline = Pipeline(stt, self.tts, self.player, self.voices, self.cfg,
                                     self.rewriter, emit=self._on_pipeline_event)
            self.pipeline.start()
            self.segmenter.start()
            self.log("info", "語音克隆就緒")

    def _activate_rvc(self):
        v = self.voices.current
        if not self.rvc.connected:
            self._ensure_engine("rvc")
            self.backends["rvc"] = "connecting"
            self.push_state()
            try:
                self.rvc.connect()
            except Exception as e:
                self.backends["rvc"] = "down"
                raise RuntimeError(f"{e}，{self._engine_hint('rvc')}") from e
        if not v or not v.has_rvc:
            self.backends["rvc"] = "connected"
            return
        if self.rvc.loaded_key != v.key:
            self.backends["rvc"] = "loading"
            self.push_state()
            try:
                info = self.rvc.load(v, out_sr=self.player.output_sr)
            except Exception:
                self.backends["rvc"] = "error"
                raise
            self.log("info", f"RVC 已載入 {v.name}（模型 {info.get('model_sr')} Hz，"
                             f"區塊 {info.get('block_time', 0):.2f}s，{info.get('load_s', 0)}s）")
        else:
            self.rvc.reset()
        self.backends["rvc"] = "ready"

    # ================= 聲音 =================
    def select_voice(self, key: str):
        if key not in self.voices.voices:
            raise ValueError(f"沒有這個聲音：{key}")
        v = self.voices.voices[key]
        if self.mode and not v.supports(self.mode):
            need = "ref.wav + ref.txt" if self.mode == "clone" else "rvc/*.pth"
            raise ValueError(f"{v.name} 沒有{MODE_NAMES[self.mode]}素材（需要 {need}）")
        if self.raw:
            self.set_raw(False, quiet=True)     # 選了聲音＝不要原始聲音了
        self.voices.select(key)
        self._reset_level()
        self.log("info", f"切換成 {v.name}")
        self.push_state()
        if self.mode == "clone":
            if self.pipeline:
                self.pipeline.set_voice(v)
            elif self.backends["gsv"] == "ready":
                self._job(self.tts.set_voice, v)
        elif self.mode == "rvc":
            self.set_status("loading")
            self._job(self._activate, "rvc")

    def next_voice(self):
        v = self.voices.next(self.mode)
        if v:
            self.select_voice(v.key)

    # ================= 熱插拔 =================
    def start_voice_watch(self, interval: float = 1.5):
        with self._voice_lock:
            self.assign_hotkeys()
        def loop():
            while True:
                time.sleep(interval)
                try:
                    with self._voice_lock:
                        changes = self.voices.rescan()
                    if changes:
                        self._voices_changed(changes)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
        threading.Thread(target=loop, name="voice-watch", daemon=True).start()

    def _voices_changed(self, changes: dict, quiet: bool = False):
        def names(keys):
            return "、".join(self.voices.voices[k].name if k in self.voices.voices else k for k in keys)
        if not quiet:
            if changes.get("added"):
                self.log("info", f"新增了 {names(changes['added'])}")
            if changes.get("updated"):
                self.log("info", f"更新了 {names(changes['updated'])}")
            if changes.get("removed"):
                self.log("info", f"移除了 {names(changes['removed'])}")
        for k in changes.get("failed", []):
            self.log("error", f"{k} 不能用：{self.voices.problems.get(k, '')}")
        if changes.get("added") or changes.get("updated"):
            with self._voice_lock:
                self.assign_hotkeys(new=changes.get("added", []) + changes.get("updated", []))
        cur = self.voices.current_key
        touched = set(changes.get("updated", [])) | set(changes.get("removed", []))
        if self.rvc.loaded_key in touched:
            self.rvc.loaded_key = None             # 模型檔換了或聲音被移除，下次重新載入
        if cur in touched and hasattr(self.tts, "forget_weights"):
            self.tts.forget_weights()
        if self.mode:
            self._pick_voice_for(self.mode)
            if self.voices.current_key != cur or cur in touched:
                self._reload_current()
        if self.on_voices_changed:
            try:
                self.on_voices_changed()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        self.push_state()

    def _reload_current(self):
        v = self.voices.current
        if self.mode == "rvc":
            self.set_status("loading")
            self._job(self._activate, "rvc")
        elif self.mode == "clone" and v and v.has_gsv:
            if self.pipeline:
                self.pipeline.set_voice(v)
            elif self.backends["gsv"] == "ready":
                self._job(self.tts.set_voice, v)

    def import_voice(self, zip_path, *, replace: bool = False, name_hint: str | None = None) -> str:
        with self._voice_lock:
            before = set(self.voices.voices)
            key = self.voices.import_zip(zip_path, replace=replace, name_hint=name_hint)
        self._voices_changed({"updated" if key in before else "added": [key]})
        return key

    def trash_voice(self, key: str) -> str:
        with self._voice_lock:
            name = self.voices.voices[key].name if key in self.voices.voices else key
            tid = self.voices.trash(key)
        self.log("info", f"已刪除 {name}")
        self._voices_changed({"removed": [key]}, quiet=True)
        return tid

    def restore_voice(self, tid: str) -> str:
        with self._voice_lock:
            key = self.voices.restore(tid)
        self._voices_changed({"added": [key]})
        return key

    def rename_voice(self, key: str, name: str) -> str:
        """改聲音的名字（資料夾名稱一起改），回傳新的 key。模型本身沒變，不用重新載入 RVC。"""
        with self._voice_lock:
            old_name = self.voices.voices[key].name if key in self.voices.voices else key
            new_key = self.voices.rename(key, name)
            v = self.voices.voices[new_key]
        for bank in (self.sounds, self.takes):
            if bank is not None:
                bank.rename_voice(key, new_key, v.name)
        if self.rvc.loaded_key == key:
            self.rvc.loaded_key = new_key
        if new_key != key and self.voices.current_key == new_key and self.mode == "clone" and v.has_gsv:
            self._reload_current()                 # 參考音檔、權重的路徑換了
        if old_name != v.name:
            self.log("info", f"{old_name} 改名為 {v.name}")
        if self.on_voices_changed:
            try:
                self.on_voices_changed()           # 快捷鍵是用 key 註冊的
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        self.push_state()
        return new_key

    def export_voice(self, key: str, out_dir):
        with self._voice_lock:
            return self.voices.export(key, out_dir)

    # ================= 原始聲音 =================
    def set_raw(self, on: bool, quiet: bool = False):
        """打開：另開一路麥克風直接送到輸出（不變聲）；關掉：回到目前模式的聲音。"""
        on = bool(on)
        if on == self.raw:
            return
        if on:
            self._open_raw()
            self.raw = True
            if self.output == "file":           # 原始聲音只有即時播放，沒有東西可以存
                self.output = "live"
                self._apply_output()
            self.segmenter.ui_pressed.clear()
            if self.pipeline:
                self.pipeline.cancel_current(quiet=True)
            self.player.clear()
            self.log("info", "原始聲音：麥克風的原音直接送出去，沒有變聲")
        else:
            self._close_raw()
            self.raw = False
            self.player.clear()
            if self.mode == "rvc" and self.rvc.ready:
                self._job(self.rvc.reset)       # 丟掉開原始聲音之前累積的半個區塊
            if not quiet:
                v = self.voices.current
                self.log("info", f"改回{v.name}的聲音" if v else "關掉原始聲音")
        self.push_state()

    def _reset_level(self):
        """自動平衡音量：換了聲音就重新估計（每個聲音本來的大小聲差很多）。"""
        f = getattr(self.player, "reset_level", None)
        if f:
            f()

    def toggle_raw(self):
        self.set_raw(not self.raw)

    def _open_raw(self):
        if self.capture is None or getattr(self.capture, "_stream", True) is None:
            raise ValueError("找不到麥克風。插上麥克風後在「設定 → 麥克風」選它")
        factory = self.passthrough_factory
        if factory is None:
            from .audio_io import Passthrough as factory
        try:
            self._raw = factory(getattr(self.capture, "device", None), self.player)
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001 — PortAudio 的錯誤是英文
            raise ValueError(f"打不開麥克風，可能被其他程式獨佔或已經拔掉（{e}）") from e

    def _close_raw(self):
        r, self._raw = self._raw, None
        if r is not None:
            r.close()

    def _reopen_raw(self):
        """換了麥克風或輸出裝置：原始聲音那一路也要換過去（取樣率跟著新的輸出）。"""
        if not self.raw:
            return
        self._close_raw()
        try:
            self._open_raw()
        except ValueError as e:
            self.raw = False
            self.log("error", f"原始聲音關掉了：{e}")

    # ================= 操作 =================
    def ptt(self, down: bool):
        (self.segmenter.ui_pressed.set if down else self.segmenter.ui_pressed.clear)()

    def cancel(self):
        if self.pipeline and self.mode == "clone":
            self.pipeline.cancel_current()
        self.player.clear()
        if self.fx_playing:
            self.stop_sound()

    def say(self, text: str):
        text = (text or "").strip()
        if not text:
            raise ValueError("請輸入文字")
        if self.mode != "clone" or self.pipeline is None:
            raise ValueError("試唸只能在「語音克隆」模式、而且載入完成後使用")
        cur = self.voices.current
        if not cur or not cur.has_gsv:
            raise ValueError(f"{cur.name if cur else '目前沒有選聲音，'}沒有語音克隆素材")
        self.pipeline.say(text, save=self._save_clone_take if self.output == "file" else None)

    # ================= 第一次使用的設定引導 =================
    def set_setup_done(self, done: bool):
        self.setup_done = bool(done)
        self._save_prefs()
        self.push_state()

    def preview(self, text: str, device: str | None = None):
        """「試一句」：用目前的聲音唸一句，播到使用者選的裝置（不送 Discord）。播完推 {"type": "preview"}。"""
        text = (text or "").strip()
        if not text:
            raise ValueError("請輸入要唸的句子")
        if not self.clone_available:
            raise ValueError(NO_CLONE)
        if self.mode != "clone" or self.pipeline is None:
            raise ValueError("語音克隆還在載入，等一下再試")
        cur = self.voices.current
        if not cur or not cur.has_gsv:
            raise ValueError("還沒有可以語音克隆的聲音，先匯入一個")
        factory = self.preview_factory
        if factory is None:
            from .player import OneOff as factory
        old, self._preview_out = self._preview_out, None
        if old is not None:        # 上一句還沒播完（或被丟掉了）：直接換新的
            old.close()
        try:
            out = factory(device or "default")
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001 — PortAudio 的錯誤訊息是英文
            raise ValueError(f"打不開這個播放裝置，可能被其他程式獨佔或已經拔掉（{e}）") from e
        self._preview_out = out
        self.pipeline.say(text, out=out, on_done=lambda ok, err: threading.Thread(
            target=self._preview_finish, args=(out, ok, err), name="preview", daemon=True).start())

    def _preview_finish(self, out, ok: bool, err: str):
        deadline = time.time() + 60
        while ok and out.is_playing and time.time() < deadline:
            time.sleep(0.05)
        time.sleep(0.2)            # 裝置緩衝裡最後一點聲音播完再關
        out.close()
        if self._preview_out is out:
            self._preview_out = None
            self.emit({"type": "preview", "state": "done" if ok else "fail", "text": err})

    # ================= 轉換音檔 =================
    def tool_status(self) -> dict:
        """音效板的選用工具在不在：url = yt-dlp（從網址新增）、uvr = UVR5 模型（去掉背景音樂）。"""
        from . import ytdl
        uvr = Path(self.cfg.engines.rvc_dir) / "assets" / "uvr5_weights" / f"{UVR_MODEL}.pth"
        return {"url": ytdl.exe() is not None, "uvr": uvr.is_file()}

    def _convert_voice(self, voice_key: str | None = None):
        """新增音效要用的聲音：voice_key 有給就用它（兩種模式都行、不用是目前選的），沒給就用目前的聲音。"""
        if voice_key:
            v = self.voices.voices.get(voice_key)
            if v is None:
                raise ValueError("找不到這個聲音，可能已經刪掉了")
            if not v.has_rvc:
                raise ValueError(f"「{v.name}」沒有即時變聲模型，不能用來轉換音效")
            return v
        if self.mode != "rvc":
            raise ValueError("先切到「即時變聲」再轉換音檔")
        v = self.voices.current
        if not v or not v.has_rvc:
            raise ValueError("目前的聲音沒有即時變聲模型，換一個聲音再試")
        return v

    def _convert_opts(self, start, end, uvr: bool, raw: bool = False) -> dict:
        """新增音效的共用檢查：片段時間、去背景聲。回傳要給 RVCClient.convert 的選項。
        raw（不變聲）用不到引擎：不去背景聲，只回傳 start / end。"""
        if self.convert_state.get("state") == "running" or self._draft_busy():
            raise ValueError("上一個音檔還在轉換，等它做完再試")
        start = parse_time(start, "開始時間")
        end = parse_time(end, "結束時間")
        if start is not None and end is not None and end <= start:
            raise ValueError("結束時間要比開始時間晚")
        if raw:
            return {"start": start, "end": end}
        if uvr and not self.tool_status()["uvr"]:
            raise ValueError("缺少去背景聲的模型（engines\\rvc\\assets\\uvr5_weights），把整包重新解壓一次")
        if not uvr and start is None and end is None:
            return {}
        return {"start": start, "end": end, "uvr": bool(uvr)}

    def convert_file(self, src, name: str = "", start=None, end=None, uvr: bool = False, raw: bool = False,
                     voice_key: str | None = None, pitch: int | None = None):
        """用一個聲音（RVC；voice_key，沒給＝目前的；pitch 沒給＝那個聲音的設定）轉換一整個音檔，做完存成音效板的按鈕。進度放在 snapshot()["convert"]。
        start / end（秒或 "1:23"）只取一段；uvr = 先用 UVR5 去掉背景音樂；raw = 不變聲，照原本的聲音存。"""
        opts = self._convert_opts(start, end, uvr, raw)
        v = None if raw else self._convert_voice(voice_key)
        src = Path(src)
        if self._source is not None and self._source != src:
            self._drop_source()                 # 下載好還沒剪的那個不要了
        self._convert_seq += 1
        if raw:
            self._start_raw_sound(src, {"id": self._convert_seq, "name": name or src.name}, opts)
            return
        self.convert_state = {"state": "running", "id": self._convert_seq, "name": name or src.name,
                              "voice": v.name, "started": time.time(), "stage": "convert", "uvr": bool(uvr)}
        self.log("info", f"開始轉換音檔「{self.convert_state['name']}」，轉換時即時變聲會暫停")
        self.push_state()
        self._job(self._run_convert, src, v.key, self._convert_seq, None, clamp_pitch(pitch), opts)

    def convert_url(self, url: str, work):
        """從網址新增音效，第一步：yt-dlp 只下載聲音（自己的執行緒，不卡住換聲音）。
        下載好之後狀態變成 ready，等使用者在介面上裁剪、試聽，再呼叫 convert_source() 轉換。"""
        from . import ytdl
        if self.convert_state.get("state") == "running":
            raise ValueError("上一個音檔還在轉換，等它做完再試")
        url = (url or "").strip()
        if not ytdl.is_url(url):
            raise ValueError("這不是網址，貼 http 開頭的影片網址")
        if not self.tool_status()["url"]:
            raise ValueError("缺少下載工具（engines\\yt-dlp\\yt-dlp.exe），把整包重新解壓一次")
        self._drop_source()
        self._drop_draft()
        self._convert_seq += 1
        self.convert_state = {"state": "running", "id": self._convert_seq, "name": url, "started": time.time(),
                              "stage": "download", "progress": 0, "title": True}
        self.log("info", "開始下載影片的聲音")
        self.push_state()
        threading.Thread(target=self._run_download, args=(url, Path(work), self._convert_seq),
                         name="ytdl", daemon=True).start()

    def _run_download(self, url: str, work: Path, seq: int):
        from . import ytdl
        last = [0.0]

        def progress(p: float):
            if self.convert_state.get("id") != seq or time.time() - last[0] < 0.5:
                return
            last[0] = time.time()
            self.convert_state = {**self.convert_state, "progress": round(p, 1)}
            self.push_state()

        try:
            path, title, duration = ytdl.download(url, work, progress,
                                                  log=lambda t: print("[yt-dlp]", t, flush=True))
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, ytdl.DownloadError):
                traceback.print_exc()
            text = str(e) if isinstance(e, ytdl.DownloadError) else f"下載失敗：{e}"
            if self.convert_state.get("id") == seq:
                self.convert_state = {**self.convert_state, "state": "fail", "text": text}
            self.log("error", text)
            self.push_state()
            return
        if self.convert_state.get("id") != seq:
            path.unlink(missing_ok=True)
            return
        self._source = path
        self.convert_state = {"state": "ready", "id": seq, "name": title, "duration": duration, "title": True,
                              "src_id": f"{seq}-{path.suffix.lstrip('.')}"}
        self.log("info", f"下載好了：「{title}」，選好要哪一段再加入")
        self.push_state()

    def source_path(self) -> Path | None:
        """下載（或上傳）好、等裁剪的音檔（介面畫波形、試聽用）；已經開始轉換的草稿也算（回去改片段時用）。"""
        d = self.draft
        if d is not None and not d["target"] and d["src"].is_file():
            return d["src"]
        return self._ready_source()

    def _ready_source(self) -> Path | None:
        p = self._source
        return p if self.convert_state.get("state") == "ready" and p and p.is_file() else None

    def convert_source(self, start=None, end=None, uvr: bool = False, raw: bool = False,
                       voice_key: str | None = None, pitch: int | None = None):
        """從網址新增音效，第二步：用介面上選的那一段（＋選用的去背景聲）轉換，存進音效板。
        raw = 不變聲；voice_key = 用哪個聲音（沒給＝目前的）；pitch = 音高（沒給＝那個聲音的設定）。"""
        src = self._ready_source()
        if src is None:
            raise ValueError("下載的檔案不見了，重新貼一次網址")
        opts = self._convert_opts(start, end, uvr, raw)
        v = None if raw else self._convert_voice(voice_key)
        st = self.convert_state
        self._source = None
        if raw:
            self._start_raw_sound(src, {"id": st["id"], "name": st["name"], "title": True}, opts)
            return
        self.convert_state = {"state": "running", "id": st["id"], "name": st["name"], "voice": v.name,
                              "started": time.time(), "stage": "convert", "uvr": bool(uvr), "title": True}
        self.log("info", f"開始轉換「{st['name']}」，轉換時即時變聲會暫停")
        self.push_state()
        self._job(self._run_convert, src, v.key, st["id"], None, clamp_pitch(pitch), opts)

    def _start_raw_sound(self, src: Path, st: dict, opts: dict):
        """新增不變聲的音效：只解碼、剪片段，不用變聲引擎，所以不排進 _jobs（免得等引擎啟動）。"""
        self.convert_state = {**st, "state": "running", "started": time.time(), "stage": "raw", "raw": True}
        self.push_state()
        threading.Thread(target=self._run_raw_sound, args=(src, self.convert_state, opts),
                         name="raw-sound", daemon=True).start()

    def _run_raw_sound(self, src: Path, st: dict, opts: dict):
        from .sounds import RAW_SR, decode_audio, write_wav
        dst = src.with_name("out.wav")
        try:
            if self.sounds is None:
                raise ValueError("音效板沒有啟用")
            x = decode_audio(src, **opts)
            # 疊加取樣時可能略微超過 1.0；先壓回來，免得寫成 16-bit 時被硬截斷
            write_wav(dst, RAW_SR, x / max(1.0, float(np.abs(x).max())))
            keep = src
            if opts["start"] is not None or opts["end"] is not None:   # 留剪好的那段，之後想換成某個聲音時用
                keep = src.with_name("pre.wav")
                shutil.copyfile(dst, keep)
            name = st["name"] if st.get("title") else Path(st["name"]).stem
            sound = self.sounds.add(dst, name, src=keep, raw=True)
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, ValueError):
                traceback.print_exc()
            done = {**st, "state": "fail", "text": str(e)}
            self.log("error", f"加入音效失敗：{e}")
        else:
            done = {**st, "state": "done", "sound": sound["id"], "seconds": sound["seconds"]}
            self.log("info", f"已加入音效板「{sound['name']}」（不變聲）")
        # 先清暫存再改狀態：狀態一改就能加下一個，那時同名的檔案可能已經是新的了
        for f in (dst, src, src.with_name("pre.wav")):
            f.unlink(missing_ok=True)
        self.convert_state = done
        self.push_state()

    def discard_source(self):
        """不要了：刪掉下載好、還沒轉換的音檔，和還沒加入的草稿。"""
        if self.convert_state.get("state") == "ready":
            self.convert_state = {}
        self._drop_source()
        self._drop_draft()
        self.push_state()

    def set_source(self, path, name: str):
        """上傳的音檔：跟網址下載好的一樣，狀態變 ready，等介面上裁剪（GET /api/convert/source 拿得到）。"""
        if self.convert_state.get("state") == "running" or self._draft_busy():
            raise ValueError("上一個音檔還在轉換，等它做完再試")
        path = Path(path)
        if self._source is not None and self._source != path:
            self._drop_source()
        self._drop_draft()
        self._convert_seq += 1
        self._source = path
        self.convert_state = {"state": "ready", "id": self._convert_seq, "name": Path(name).stem or name,
                              "src_id": f"{self._convert_seq}-{path.suffix.lstrip('.')}"}
        self.push_state()

    # ================= 新增音效的草稿：一次轉好幾個聲音、試聽，滿意了才加入 =================
    # 來源（下載或上傳好的音檔，或既有音效留著的原始音檔）放在 sounds/_draft/；剪片段、去背景聲只做一次（pre.wav），
    # 每個聲音版本都拿它轉。轉換排進 _jobs，一個一個做；改了音高或多勾一個聲音，已經轉好的照樣留著。
    def _draft_busy(self) -> bool:
        d = self.draft
        return bool(d and d["busy"])

    def draft_view(self) -> dict | None:
        d = self.draft
        if d is None:
            return None
        with self._draft_lock:
            return {"id": d["id"], "name": d["name"], "target": d["target"], "replace": d["replace"],
                    "duration": d.get("duration"), "busy": d["busy"], "stage": d.get("stage", ""),
                    "start": d["prep"][0] if d["prep"] else None, "end": d["prep"][1] if d["prep"] else None,
                    "uvr": bool(d["prep"] and d["prep"][2]), "error": d.get("error", ""),
                    "items": [{k: it.get(k) for k in ("n", "voice", "voice_key", "pitch", "raw", "state", "text",
                                                     "seconds")} for it in d["items"]]}

    def _draft_dir(self) -> Path:
        return self.sounds.root / "_draft"

    def _new_draft(self, src: Path, name: str, *, target: str | None = None, replace: str | None = None,
                   duration=None) -> dict:
        """建立草稿：來源檔搬（或複製）進 sounds/_draft/。"""
        self._drop_draft()
        work = self._draft_dir()
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        ext = src.suffix.lower()
        dst = work / ("src" + (ext if ext.isascii() and len(ext) <= 6 else ""))
        if target:
            shutil.copyfile(src, dst)
        else:
            shutil.move(str(src), dst)
        self._draft_seq += 1
        self.draft = {"id": self._draft_seq, "name": name, "target": target, "replace": replace, "src": dst,
                      "work": work, "pre": None, "prep": None, "items": [], "busy": False, "next": 0,
                      "duration": duration}
        return self.draft

    def _drop_draft(self):
        with self._draft_lock:
            d, self.draft = self.draft, None
        if d is not None:
            shutil.rmtree(d["work"], ignore_errors=True)

    def draft_from_sound(self, sid: str, vid: str | None = None):
        """既有的音效再加聲音版本（vid 是 None），或重新轉換某個版本（vid）：來源是當初留下來的原始音檔，不用再剪。"""
        if self.sounds is None:
            raise ValueError("音效板沒有啟用")
        if self.convert_state.get("state") == "running" or self._draft_busy():
            raise ValueError("上一個音檔還在轉換，等它做完再試")
        d = self.sounds.get(sid)
        src = self.sounds.src_path(sid)
        if src is None:
            raise ValueError("這個音效沒有留原始音檔（比較早的版本加的），把原本的音檔重新加入一次")
        v = self.sounds.version(sid, vid) if vid is not None else None
        with self._draft_lock:
            dr = self._new_draft(src, d["name"], target=sid, replace=vid)
            if v is not None:      # 原本的版本先放進去，介面上可以先聽、跟重轉的比較
                out = dr["work"] / "item-0.wav"
                shutil.copyfile(self.sounds.path(sid, vid), out)
                dr["items"] = [{"n": 0, "voice": v.get("voice", ""), "voice_key": v.get("voice_key", ""),
                                "pitch": v.get("pitch"), "raw": bool(v.get("raw")), "state": "done",
                                "seconds": v.get("seconds"), "out": out}]
                dr["next"] = 1
        self.push_state()

    def draft_convert(self, start=None, end=None, uvr: bool = False, items=()):
        """草稿要哪些聲音版本：items = [{voice: 聲音 key（"" ＝原聲、不變聲）, pitch}]。
        同一個聲音、同一個音高已經轉好的留著；沒選的丟掉；新的排隊轉換。片段或去背景聲改了就全部重做。"""
        if self.sounds is None:
            raise ValueError("音效板沒有啟用")
        if self.convert_state.get("state") == "running":
            raise ValueError("影片還在下載，等它好了再試")
        want = []
        for it in items or ():
            key = str((it or {}).get("voice") or "")
            if any(w[0] == key for w in want):
                continue
            if key:
                v = self.voices.voices.get(key)
                if v is None:
                    raise ValueError("找不到這個聲音，可能已經刪掉了")
                if not v.has_rvc:
                    raise ValueError(f"「{v.name}」沒有即時變聲模型，不能用來轉換音效")
                p = it.get("pitch")
                try:
                    pitch = clamp_pitch(v.rvc.get("pitch", 0) if p is None else int(p))
                except (TypeError, ValueError):
                    raise ValueError("音高要是 −24 到 +24 的整數") from None
                want.append((key, pitch, v.name))
            else:
                want.append(("", None, ""))
        if not want:
            raise ValueError("至少選一個聲音")
        with self._draft_lock:
            d = self.draft
            if d is None:
                src = self._ready_source()
                if src is None:
                    raise ValueError("音檔不見了，重新選一次")
                st = self.convert_state
                name = st.get("name") or src.name
                d = self._new_draft(src, name, duration=st.get("duration"))
                self._source = None
                self.convert_state = {}
            if d["target"]:
                prep = None                       # 既有音效的原始音檔已經剪好、去好背景聲
            else:
                start = parse_time(start, "開始時間")
                end = parse_time(end, "結束時間")
                if start is not None and end is not None and end <= start:
                    raise ValueError("結束時間要比開始時間晚")
                if uvr and not self.tool_status()["uvr"]:
                    raise ValueError("缺少去背景聲的模型（engines\\rvc\\assets\\uvr5_weights），把整包重新解壓一次")
                prep = (start, end, bool(uvr)) if (start is not None or end is not None or uvr) else None
            if prep != d["prep"]:                 # 片段改了：之前轉好的都不能用
                for it in d["items"]:
                    if it.get("out"):
                        it["out"].unlink(missing_ok=True)
                if d["pre"]:
                    d["pre"].unlink(missing_ok=True)
                d.update(prep=prep, pre=None, items=[])
            old = {(it["voice_key"], it["pitch"]): it for it in d["items"]}
            new = []
            for key, pitch, name in want:
                it = old.pop((key, pitch), None)
                if it is None or it["state"] == "fail":
                    it = {"n": d["next"], "voice": name, "voice_key": key, "pitch": pitch, "raw": not key,
                          "state": "queued"}
                    d["next"] += 1
                new.append(it)
            for it in old.values():
                if it.get("out"):
                    it["out"].unlink(missing_ok=True)
            d["items"] = new
            d["error"] = ""
            start_job = not d["busy"] and any(it["state"] == "queued" for it in new)
            if start_job:
                d["busy"] = True
        if start_job:
            n = sum(it["state"] == "queued" for it in new)
            self.log("info", f"開始轉換「{d['name']}」的 {n} 個聲音版本" + ("，轉換時即時變聲會暫停" if any(
                it["state"] == "queued" and not it["raw"] for it in new) else ""))
            self._job(self._run_draft, d["id"])
        self.push_state()

    def _run_draft(self, did: int):
        from .sounds import RAW_SR, decode_audio, write_wav
        used_rvc = False
        try:
            while True:
                with self._draft_lock:
                    d = self.draft
                    if d is None or d["id"] != did:
                        return
                    it = next((x for x in d["items"] if x["state"] == "queued"), None)
                    if it is None:
                        return
                    it["state"] = "running"
                    need_pre = d["prep"] is not None and d["pre"] is None
                    d["stage"] = "prep" if need_pre else "convert"
                    src, prep, work = d["src"], d["prep"], d["work"]
                self.push_state()
                out = work / f"item-{it['n']}.wav"
                try:
                    if need_pre:
                        pre = self._draft_prepare(src, prep, work)
                        with self._draft_lock:
                            if self.draft is d and d["prep"] == prep:
                                d["pre"] = pre
                            d["stage"] = "convert"
                        self.push_state()
                    inp = d["pre"] or src
                    if it["raw"]:
                        x = decode_audio(inp)
                        write_wav(out, RAW_SR, x / max(1.0, float(np.abs(x).max())))
                        secs = round(len(x) / RAW_SR, 2)
                    else:
                        used_rvc = True
                        self._load_rvc_voice(it["voice_key"])
                        info = self.rvc.convert(inp, out, it["pitch"])
                        secs = info.get("seconds")
                except Exception as e:  # noqa: BLE001
                    if not isinstance(e, ValueError):
                        traceback.print_exc()
                    text = re.sub(r"^(ValueError|FileNotFoundError|RuntimeError|RVCError): ", "", str(e))
                    self.log("error", f"轉換「{it['voice'] or '原聲'}」失敗：{text}")
                    with self._draft_lock:
                        it.update(state="fail", text=text)
                        if need_pre and self.draft is d:      # 剪片段／去背景聲失敗：其他的也做不了
                            for x in d["items"]:
                                if x["state"] == "queued":
                                    x.update(state="fail", text=text)
                            d["error"] = text
                    out.unlink(missing_ok=True)
                else:
                    with self._draft_lock:
                        if self.draft is d and any(x is it for x in d["items"]):
                            it.update(state="done", seconds=secs, out=out)
                        else:                                 # 轉換中被取消勾選或整個不要了
                            out.unlink(missing_ok=True)
                self.push_state()
        finally:
            with self._draft_lock:
                d = self.draft
                if d is not None and d["id"] == did:
                    d["busy"] = False
                    d["stage"] = ""
            if used_rvc:
                self._restore_live_voice()
            self.push_state()

    def _draft_prepare(self, src: Path, prep: tuple, work: Path) -> Path:
        """剪片段（＋去背景聲），寫成 pre.wav，之後每個聲音版本都拿它轉，加入音效板時當原始音檔留著。"""
        from .sounds import RAW_SR, decode_audio, write_wav
        start, end, uvr = prep
        pre = work / "pre.wav"
        if uvr:          # 去背景聲要用變聲引擎（UVR5 在引擎那邊）
            self._connect_rvc()
            self.rvc.prepare(src, pre, start=start, end=end, uvr=True)
        else:
            x = decode_audio(src, start, end)
            write_wav(pre, RAW_SR, x / max(1.0, float(np.abs(x).max())))
        return pre

    def draft_file(self, n: int) -> Path:
        with self._draft_lock:
            d = self.draft
            it = d and next((x for x in d["items"] if x["n"] == n and x["state"] == "done"), None)
            if not it or not it["out"].is_file():
                raise KeyError("這個聲音版本還沒轉好")
            return it["out"]

    def draft_commit(self, keep=None, name: str | None = None) -> dict:
        """把草稿裡勾選的版本存進音效板：新的音效、既有音效多幾個版本，或換掉原本的某個版本。"""
        from .sounds import clean_name
        with self._draft_lock:
            d = self.draft
            if d is None:
                raise ValueError("沒有要加入的音效，重新新增一次")
            if d["busy"]:
                raise ValueError("還在轉換，等它做完再加入")
            keep = None if keep is None else {int(k) for k in keep}
            its = [it for it in d["items"] if it["state"] == "done" and (keep is None or it["n"] in keep)]
            if not its:
                raise ValueError("至少留一個聲音版本")
            self.draft = None
        try:
            sid = d["target"]
            if sid and d["replace"] is not None:
                it = its[0]
                if self.fx_playing == sid:
                    self.stop_sound()
                self.sounds.replace_audio(sid, it["out"], it["pitch"], voice=it["voice"], voice_key=it["voice_key"],
                                          vid=d["replace"], raw=it["raw"])
            else:
                first = 0
                if not sid:
                    it = its[0]
                    keep_src = d["pre"] if d["pre"] and d["pre"].is_file() else d["src"]
                    extra = {"raw": True} if it["raw"] else {}
                    sound = self.sounds.add(it["out"], clean_name(name or d["name"]), it["voice"],
                                            voice_key=it["voice_key"], pitch=it["pitch"], src=keep_src, **extra)
                    sid, first = sound["id"], 1
                for i, it in enumerate(its[first:]):
                    self.sounds.add_version(sid, it["out"], it["voice"], voice_key=it["voice_key"], pitch=it["pitch"],
                                            raw=it["raw"], select=bool(d["target"]) and i == 0)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            with self._draft_lock:
                if self.draft is None:
                    self.draft = d          # 存不進去：草稿留著，可以再試
            raise ValueError(f"存不進音效板：{e}") from e
        shutil.rmtree(d["work"], ignore_errors=True)
        s = self.sounds.get(sid)
        self.log("info", f"「{s['name']}」已" + ("換成新的版本" if d["replace"] is not None
                                                 else f"加入 {len(its)} 個聲音版本" if d["target"] else "加入音效板"))
        self.push_state()
        return {"sound": sid, "name": s["name"], "count": len(its), "replace": d["replace"] is not None,
                "added": bool(d["target"]) and d["replace"] is None}

    # ---------- 音效的聲音版本 ----------
    def select_sound_version(self, sid: str, vid: str):
        self.sounds.select_version(sid, vid)
        if self.fx_playing == sid:          # 正在播：換成這個版本從頭播
            self._start_sound(sid, 0.0)
        else:
            self.push_state()

    def delete_sound_version(self, sid: str, vid: str) -> dict:
        if self.fx_playing == sid and self.sounds.version(sid)["vid"] == vid:
            self.stop_sound()
        v = self.sounds.remove_version(sid, vid)
        self.push_state()
        return v

    def restore_sound_version(self, sid: str, vid: str) -> dict:
        v = self.sounds.restore_version(sid, vid)
        self.push_state()
        return v

    def _drop_source(self):
        if self._source is not None:
            self._source.unlink(missing_ok=True)
            self._source = None

    def repitch_sound(self, sid: str, pitch: int, voice_key: str | None = None):
        """事後調整音高／換聲音：拿原始音檔重新轉換，換掉這顆按鈕的聲音（兩種模式都可以）。
        voice_key 沒給＝用當初的聲音；給了＝改用那個聲音（要有即時變聲模型）。"""
        if self.sounds is None:
            raise ValueError("音效板沒有啟用")
        if self.convert_state.get("state") == "running":
            raise ValueError("上一個音檔還在轉換，等它做完再試")
        if self._draft_busy():
            raise ValueError("上一個音檔還在轉換，等它做完再試")
        d = self.sounds.get(sid)
        src = self.sounds.src_path(sid)
        if src is None:
            raise ValueError("這個音效沒有留原始音檔，不能重新轉換。把原本的音檔重新加入一次")
        old = d.get("voice_key") or ""
        if voice_key:
            v = self.voices.voices.get(voice_key)
            if v is None:
                raise ValueError("找不到這個聲音，可能已經刪掉了")
            if not v.has_rvc:
                raise ValueError(f"「{v.name}」沒有即時變聲模型，不能用來轉換音效")
        else:
            if d.get("raw"):
                raise ValueError("這是不變聲的音效，要先選一個聲音才能轉換")
            v = self.voices.voices.get(old)
            if v is None or not v.has_rvc:
                raise ValueError(f"當初用的聲音「{d.get('voice') or old}」已經不在了，選一個別的聲音重新轉換")
        pitch = clamp_pitch(pitch)
        changed = v.key != old
        self._convert_seq += 1
        self.convert_state = {"state": "running", "id": self._convert_seq, "name": d["name"], "voice": v.name,
                              "started": time.time(), "repitch": sid, "pitch": pitch, "revoice": changed}
        self.log("info", f"用「{v.name}」、音高 {pitch:+d} 重新轉換「{d['name']}」" if changed
                 else f"用音高 {pitch:+d} 重新轉換「{d['name']}」")
        self.push_state()
        self._job(self._run_convert, src, v.key, self._convert_seq, sid, pitch)

    def _connect_rvc(self):
        if not self.rvc.connected:
            self._ensure_engine("rvc")
            try:
                self.rvc.connect()
            except Exception as e:
                self.backends["rvc"] = "down"
                raise RuntimeError(f"{e}，{self._engine_hint('rvc')}") from e

    def _load_rvc_voice(self, key: str):
        """轉換音檔用：確保 RVC 引擎連上、載入指定的聲音（不一定是目前選的）。"""
        self._connect_rvc()
        if self.rvc.loaded_key != key or not self.rvc.ready:
            self.rvc.load(self.voices.voices[key], out_sr=self.player.output_sr)

    def _run_convert(self, src: Path, key: str, seq: int, sid: str | None = None, pitch: int | None = None,
                     opts: dict | None = None):
        st = self.convert_state
        pre = src.with_name("pre.wav") if opts else None     # 剪好、去好背景聲的音檔，留著給「調整音高」用
        try:
            self._load_rvc_voice(key)
            dst = src.with_name(f"{sid}.out.wav" if sid else "out.wav")
            dst.unlink(missing_ok=True)
            info = self.rvc.convert(src, dst, pitch, **opts, pre=pre) if opts else self.rvc.convert(src, dst, pitch)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            # 伺服器回傳「ValueError: 讀不了…」這種格式，給使用者看的時候拿掉類別名稱
            text = re.sub(r"^(ValueError|FileNotFoundError|RuntimeError|RVCError): ", "", str(e))
            if self.convert_state is st:
                self.convert_state = {**st, "state": "fail", "text": text}
            self.log("error", f"音檔轉換失敗：{text}")
            return
        finally:
            self._restore_live_voice()
        if sid:
            try:
                if self.fx_playing == sid:
                    self.stop_sound()
                v = self.voices.voices.get(key)
                self.sounds.replace_audio(sid, dst, info.get("pitch", pitch),
                                          voice=v.name if v else key, voice_key=key)
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                self.convert_state = {**st, "state": "fail", "text": f"重新轉換好了但存不進去：{e}"}
                self.log("error", self.convert_state["text"])
                return
            finally:
                dst.unlink(missing_ok=True)
            self.convert_state = {**st, "state": "done", "sound": sid}
            self.log("info", f"「{st['name']}」已改成「{st.get('voice', '')}」、音高 {info.get('pitch', pitch):+d}"
                     if st.get("revoice") else f"「{st['name']}」已改成音高 {info.get('pitch', pitch):+d}")
            return
        sound = None
        if self.sounds is not None:
            try:
                name = st.get("name") or "音效"
                keep = pre if pre and pre.is_file() else src
                sound = self.sounds.add(dst, name if st.get("title") else Path(name).stem, st.get("voice", ""),
                                        voice_key=key, pitch=info.get("pitch"), src=keep)
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                self.convert_state = {**st, "state": "fail", "text": f"轉換好了但存不進音效板：{e}"}
                self.log("error", self.convert_state["text"])
                return
            finally:
                for f in (dst, src, pre):
                    if f:
                        f.unlink(missing_ok=True)
        if self.convert_state is st and st.get("id") == seq:
            self.convert_state = {**st, "state": "done", "sound": sound and sound["id"],
                                  "seconds": info.get("seconds"), "elapsed": info.get("elapsed")}
        self.log("info", f"音檔轉換完成（{info.get('seconds', 0):.0f} 秒的音檔，用了 {info.get('elapsed', 0):.0f} 秒）"
                         + (f"，已加入音效板「{sound['name']}」" if sound else ""))

    def _restore_live_voice(self):
        """轉換時為了用別的聲音而換了模型：即時變聲模式下換回目前選的聲音。"""
        if self.mode == "rvc" and self.rvc.connected and self.rvc.loaded_key != self.voices.current_key:
            try:
                self._activate_rvc()
            except Exception as e:  # noqa: BLE001
                self.log("error", f"換回 {self.voices.current.name if self.voices.current else '目前的聲音'} 失敗：{e}")

    # ================= 音效板 =================
    def play_sound(self, sid: str):
        """播到送給 Discord 的輸出（側音開著自己也聽得到）。正在播同一個就停掉。"""
        if self.sounds is None:
            raise ValueError("音效板沒有啟用")
        if self.fx_playing == sid:
            self.stop_sound()
            return
        self._start_sound(sid, 0.0)

    def seek_sound(self, sid: str, pos: float):
        """時間軸：從第 pos 秒開始播；正在播同一個就直接跳過去。"""
        if self.sounds is None:
            raise ValueError("音效板沒有啟用")
        self.sounds.get(sid)
        if self.fx_playing == sid and self.player.seek_fx(pos):
            self.push_state()
        else:
            self._start_sound(sid, pos)

    def _start_sound(self, sid: str, pos: float):
        sr, pcm = self.sounds.load(sid)
        self.player.play_fx(sr, pcm, pos)
        self._fx_token += 1
        self.fx_playing = sid
        self.push_state()
        threading.Thread(target=self._watch_fx, args=(self._fx_token,), name="fx-watch", daemon=True).start()

    def _watch_fx(self, token: int):
        time.sleep(0.1)
        while self._fx_token == token and self.player.fx_playing:
            time.sleep(0.05)
        if self._fx_token == token and self.fx_playing:
            self.fx_playing = None
            self.push_state()

    def stop_sound(self):
        self._fx_token += 1
        self.player.stop_fx()
        if self.fx_playing:
            self.fx_playing = None
            self.push_state()

    def rename_sound(self, sid: str, name: str):
        self.sounds.rename(sid, name)
        self.push_state()

    def delete_sound(self, sid: str) -> dict:
        if self.fx_playing == sid:
            self.stop_sound()
        d = self.sounds.remove(sid)
        self.push_state()
        return d

    def restore_sound(self, sid: str) -> dict:
        d = self.sounds.restore(sid)
        self.push_state()
        return d

    # ================= 存成音檔 =================
    def _save_clone_take(self, sr: int, pcm: np.ndarray, text: str, voice, seq: int):
        """Pipeline 的 TTS 執行緒呼叫：語音克隆整段合成好的一句，存起來給使用者下載。"""
        from .sounds import NAME_MAX, write_wav
        if self.takes is None:
            return
        tmp = self.takes.tmp_path()
        try:
            write_wav(tmp, sr, pcm)
            name = " ".join(text.split())[:NAME_MAX] or "音檔"
            item = self.takes.add(tmp, name, voice.name if voice else "", voice_key=voice.key if voice else "",
                                  kind="clone", text=text)
        finally:
            tmp.unlink(missing_ok=True)
        self.log("saved", f"已存成音檔（{item['seconds']:.1f} 秒）", seq=seq, take=item["id"],
                 seconds=item["seconds"], voice=item["voice"])
        self.push_state()

    def _record_rvc(self, utt):
        """即時變聲「存成音檔」：錄好的一段排進背景工作，用目前的聲音整段轉換（品質比即時的好）。"""
        from .sounds import write_wav
        if self.takes is None:
            return
        v = self.voices.current
        if not v or not v.has_rvc:
            self.log("error", "目前的聲音沒有即時變聲模型，換一個聲音再錄")
            return
        # 實測：耳機麥克風按了靜音時錄到的峰值約 0.00001，不擋的話引擎只會說「沒有聲音，或太短」，看不出是麥克風的問題
        if not np.abs(utt.audio).max() > 1e-3:
            self.log("error", f"錄到的 {utt.duration:.0f} 秒都是靜音，沒有轉換。檢查麥克風是不是靜音了"
                              "（耳機上的靜音鍵、收起來的麥克風桿），或到「設定 → 裝置」換一支麥克風")
            return
        src = self.takes.tmp_path()
        write_wav(src, self.cfg.audio.sample_rate, utt.audio)
        name = f"錄音 {time.strftime('%H.%M.%S')}"
        self.takes_pending += 1
        self.log("info", f"錄好了（{utt.duration:.1f} 秒），用 {v.name} 的聲音轉換中")
        self.push_state()
        self._job(self._run_take_rvc, src, v.key, name)

    def _run_take_rvc(self, src: Path, key: str, name: str):
        dst = self.takes.tmp_path()
        try:
            v = self.voices.voices.get(key)
            if v is None or not v.has_rvc:
                raise ValueError("錄音用的聲音已經不在了")
            self._load_rvc_voice(key)
            info = self.rvc.convert(src, dst)
            item = self.takes.add(dst, name, v.name, voice_key=key, pitch=info.get("pitch"), src=src, kind="rvc")
            self.log("info", f"已存成音檔「{item['name']}」（{item['seconds']:.1f} 秒）")
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            text = re.sub(r"^(ValueError|FileNotFoundError|RuntimeError|RVCError): ", "", str(e))
            self.log("error", f"錄音轉換失敗：{text}")
        finally:
            self.takes_pending = max(0, self.takes_pending - 1)
            for f in (dst, src):        # 成功時 src 已經搬進去當原始音檔
                f.unlink(missing_ok=True)
            self._restore_live_voice()

    def take_to_sound(self, tid: str) -> dict:
        """把產生的音檔複製一份到音效板（變成一顆可以播到 Discord 的按鈕）。"""
        if self.sounds is None or self.takes is None:
            raise ValueError("音效板沒有啟用")
        d = self.takes.get(tid)
        src = self.takes.src_path(tid)
        tmp_src = None
        if src is not None:                     # 即時變聲的錄音：原始錄音一起帶過去，之後可以調整音高
            tmp_src = self.sounds.tmp_path(src.suffix)
            shutil.copyfile(src, tmp_src)
        try:
            item = self.sounds.add(self.takes.path(tid), d["name"], d.get("voice", ""), voice_key=d.get("voice_key", ""),
                                   pitch=d.get("pitch"), src=tmp_src, kind=d.get("kind", ""))
        finally:
            if tmp_src is not None:
                tmp_src.unlink(missing_ok=True)
        self.push_state()
        return item

    def delete_take(self, tid: str) -> dict:
        d = self.takes.remove(tid)
        self.push_state()
        return d

    def restore_take(self, tid: str) -> dict:
        d = self.takes.restore(tid)
        self.push_state()
        return d

    # ================= AI 整理句子 =================
    @property
    def rewrite_on(self) -> bool:
        return bool(self.pipeline.rewrite_enabled) if self.pipeline else self.cfg.rewrite.enabled

    def _apply_rewrite(self, on: bool):
        self.cfg.rewrite.enabled = on      # Pipeline 還沒建立時，建立後照這個值
        if self.pipeline:
            self.pipeline.toggle_rewrite(on)

    def set_rewrite(self, on: bool):
        """關掉直接關；打開要先確認 Ollama 連得上，連不上就維持關閉並顯示原因。"""
        if not on or self.rewriter is None or not hasattr(self.rewriter, "check"):
            self.rewrite_checking = False
            self._apply_rewrite(on)
            self.push_state()
            return
        if self.rewrite_checking:
            return
        self.rewrite_checking, self.rewrite_error = True, ""
        self.push_state()
        # 不排進 _jobs：載入模型時佇列可能卡十幾秒，這裡只是一個本機 HTTP 確認
        threading.Thread(target=self._check_rewrite, name="rewrite-check", daemon=True).start()

    def _check_rewrite(self):
        try:
            err = self.rewriter.check()
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            err = f"確認 Ollama 時出錯：{e}"
        if not self.rewrite_checking:      # 確認到一半使用者又關掉了
            return
        self.rewrite_checking = False
        if not err:
            self.rewrite_error = ""
            self._apply_rewrite(True)
        else:
            self.rewrite_error = err
            self._apply_rewrite(False)
            self.log("error", err)
        self.push_state()

    def toggle_rewrite(self):
        self.set_rewrite(not (self.rewrite_on or self.rewrite_checking))

    def update_settings(self, data: dict):
        c = self.cfg
        rvc_params = {}
        for k, val in data.items():
            if k == "segmenter_mode":
                if val not in ("ptt", "vad"):
                    raise ValueError("segmenter_mode 只能是 ptt 或 vad")
                self.segmenter.mode = val
            elif k == "vad_silence_ms":
                c.segmenter.vad_silence_ms = int(val)
            elif k == "rewrite":
                self.set_rewrite(bool(val))
            elif k in ("min_chunk_length", "streaming_mode"):
                setattr(c.tts, k, int(val))
            elif k == "speed_factor":
                c.tts.speed_factor = float(val)
            elif k == "language":
                self.set_language(val)
                self._save_prefs()
            elif k in RVC_VOICE_KEYS:
                cur = self.voices.current
                if cur is None:
                    raise ValueError("還沒有任何聲音，先匯入一個")
                cur.rvc[k] = float(val) if k != "pitch" else int(val)
                rvc_params[k] = cur.rvc[k]
            elif k == "monitor":
                self.player.set_monitor(bool(val))
                self._save_prefs()
            elif k == "monitor_volume":
                self.player.set_monitor_volume(max(0.0, min(1.0, float(val))))
                self._save_prefs()
            elif k == "main_volume":
                self.player.set_main_volume(max(0.0, min(2.0, float(val))))
                self._save_prefs()
            elif k == "auto_level":
                if hasattr(self.player, "set_auto_level"):
                    self.player.set_auto_level(bool(val))
                self._save_prefs()
            elif k == "output":
                self.set_output(val)
            elif k in ("input_device", "output_device", "monitor_device"):
                self._set_device(k, val or None)
            elif k in RVC_GLOBAL_KEYS:
                setattr(c.rvc, k, val if k == "f0method" else float(val))
                rvc_params[k] = getattr(c.rvc, k)
            else:
                raise ValueError(f"未知設定：{k}")
        if RVC_VOICE_KEYS & data.keys():
            self.voices.save_overrides()
        if rvc_params and self.rvc.ready and self.rvc.loaded_key == self.voices.current_key:
            self._job(lambda: self.rvc.set_params(**rvc_params))
        self.push_state()

    def set_language(self, lang: str):
        if lang not in LANGUAGES:
            raise ValueError(f"不支援的語言：{lang}")
        self.cfg.tts.text_lang = lang
        self.cfg.stt.language = None if lang == "auto" else lang

    # ================= 裝置 =================
    def _output_is_cable(self) -> bool | None:
        name = getattr(getattr(self.player, "main", None), "name", "")
        if not name:
            return None
        from .audio_io import _is_vb_cable_playback
        return _is_vb_cable_playback(name)

    def _discord_label(self) -> str:
        """Discord 輸入裝置該選哪個（看輸出的驅動名稱，A/B 版是 CABLE-A Output）；輸出不是 VB-Cable 就空字串。"""
        if not self._output_is_cable():
            return ""
        from .audio_io import discord_input_label
        return discord_input_label(self.player.main.name)

    @staticmethod
    def _cable_bundled() -> bool:
        from .audio_io import cable_setup_path
        return cable_setup_path() is not None

    def test_cable(self):
        """「輸出」旁的「測試」：播一段測試音，確認 VB-Cable 的另一端收得到。約 1.5 秒，在自己的執行緒跑。"""
        if self.cable_test["state"] == "running":
            return
        self.cable_test = {"state": "running", "text": ""}
        self.push_state()
        threading.Thread(target=self._run_cable_test, name="cable-test", daemon=True).start()

    def _run_cable_test(self):
        probe = self.cable_probe
        if probe is None:
            from .audio_io import cable_loopback as probe
        try:
            ok, text = probe(self.player)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            ok, text = False, f"測試時出錯：{e}"
        self.cable_test = {"state": "ok" if ok else "fail", "text": text}
        self.log("info" if ok else "error", f"輸出測試：{text}")
        self.push_state()

    def _set_device(self, k: str, choice):
        with self._dev_lock:
            self._set_device_locked(k, choice)

    # ---------- 插拔 ----------
    def start_device_watch(self, interval: float = 2.0, signature=None):
        """每 interval 秒看一次系統上的裝置名單（便宜的 winmm），連續兩次一樣且跟上次不同才重新打開，
        免得裝置還在列舉到一半。"""
        if signature is None:
            from .audio_io import device_signature as signature
        try:
            applied = signature()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return
        if applied is None:
            return                                  # 不是 Windows：不偵測

        def loop():
            nonlocal applied
            last = applied
            while True:
                time.sleep(interval)
                try:
                    sig = signature()
                    if sig != applied and sig == last and self.rescan_devices():
                        applied = sig
                    last = sig
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
        threading.Thread(target=loop, name="device-watch", daemon=True).start()

    def _audio_busy(self) -> bool:
        """「測試」或「試一句」正在用自己開的串流，這時重新初始化會把它們關掉。"""
        return self.cable_test.get("state") == "running" or self._preview_out is not None

    def rescan_devices(self) -> bool:
        """插拔了裝置：全部關掉 → PortAudio 重新初始化 → 照使用者選的重新打開。
        回傳 False = 現在不方便（測試或試一句進行中），下次再試。"""
        from . import audio_io
        with self._dev_lock:
            if self._audio_busy():
                return False
            try:
                before = audio_io.list_devices()
            except Exception:  # noqa: BLE001
                before = {"inputs": [], "outputs": []}
            was_raw = self.raw
            self._close_raw()
            if self.capture is not None:
                self.capture.stop()
            self.player.close()
            (self.pa_reinit or audio_io.reinit_portaudio)()
            sr_changed, notes = self.player.reopen()
            if self.capture is not None:
                note = self.capture.reopen()
                if note:
                    notes.insert(0, note)
            if was_raw:
                try:
                    self._open_raw()
                except ValueError as e:
                    self.raw = False
                    notes.append(f"原始聲音關掉了：{e}")
            try:
                after = audio_io.list_devices()
                self.cable_installed = audio_io.has_vb_cable()
            except Exception:  # noqa: BLE001
                after = {"inputs": [], "outputs": []}
            self.devices_rev += 1
        names = lambda d: {x["name"] for k in ("inputs", "outputs") for x in d[k]}   # noqa: E731
        added, gone = names(after) - names(before), names(before) - names(after)
        parts = ([f"插上了 {'、'.join(sorted(added))}"] if added else []) +                 ([f"拔掉了 {'、'.join(sorted(gone))}"] if gone else [])
        self.log("info", "裝置有變動：" + "；".join(parts) if parts else "裝置有變動，已重新連接")
        for n in notes:
            self.log("error" if "找不到" in n or "打不開" in n or "關掉" in n else "info", n)
        if sr_changed and self.mode == "rvc":
            self.rvc.loaded_key = None              # RVC 依輸出取樣率建緩衝，要重新載入
            self.set_status("loading")
            self._job(self._activate, "rvc")
        self.cable_test = {"state": "", "text": ""}
        self.push_state()
        return True

    def _set_device_locked(self, k: str, choice):
        try:
            if k == "input_device":
                if self.capture is None:
                    raise ValueError("收音還沒啟動")
                self.capture.set_device(choice)
                self.log("info", f"麥克風換成 {self.capture.name}")
            elif k == "monitor_device":
                self.player.set_monitor_device(choice or "default")
            else:
                sr_changed = self.player.set_main(choice or "auto")
                self.cable_test = {"state": "", "text": ""}   # 換了裝置，上次的測試結果不算數
                self.log("info", f"輸出裝置換成 {self.player.main.name}")
                if sr_changed and self.mode == "rvc":
                    self.rvc.loaded_key = None      # RVC 依輸出取樣率建緩衝，要重新載入
                    self.set_status("loading")
                    self._job(self._activate, "rvc")
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001 — PortAudio 的錯誤訊息是英文，換成看得懂的
            raise ValueError(f"打不開這個裝置，可能被其他程式獨佔或已經拔掉（{e}）") from e
        if k != "monitor_device":
            self._reopen_raw()
        self._save_prefs()

    # ================= 快捷鍵 =================
    def global_hotkeys(self) -> dict:
        c = self.cfg
        return {"ptt_key": c.segmenter.ptt_key, **c.hotkeys.model_dump()}

    def _set_global_hotkey(self, name: str, key: str):
        if name == "ptt_key":
            self.cfg.segmenter.ptt_key = key
        else:
            setattr(self.cfg.hotkeys, name, key)

    def assign_hotkeys(self, new=None):
        """沒有快捷鍵或跟別人撞到的聲音，自動往後配（F1–F12 → Ctrl+F1… ），存在 overrides.json。"""
        changed = self.voices.auto_hotkeys(self.global_hotkeys().values(), new=new)
        for k in changed:
            v = self.voices.voices[k]
            self.log("info", f"{v.name} 的快捷鍵設成 {v.hotkey.upper()}")
        return changed

    def hotkey_owner(self, key: str, *, skip: str = "") -> str | None:
        """這個鍵已經給了誰（顯示用的名字）；skip 是正在改的那一個（"global:名稱" 或 "voice:key"）。"""
        for n, k in self.global_hotkeys().items():
            if k and k == key and f"global:{n}" != skip:
                return HOTKEY_LABELS[n]
        for v in self.voices.voices.values():
            if v.hotkey and v.hotkey == key and f"voice:{v.key}" != skip:
                return v.name
        return None

    def set_hotkey(self, target: str, key: str):
        """介面上改快捷鍵。target：「global:toggle_mode」或「voice:<聲音資料夾名>」；key 空字串＝不要快捷鍵。"""
        from .voices import norm_hotkey
        key = norm_hotkey(key)
        kind, _, name = str(target).partition(":")
        if kind == "global":
            if name not in GLOBAL_HOTKEYS:
                raise ValueError(f"未知的快捷鍵：{name}")
            if not key and name == "ptt_key":
                raise ValueError("按住說話一定要有一個鍵")
        elif kind == "voice":
            if name not in self.voices.voices:
                raise ValueError("找不到這個聲音，可能剛被刪掉")
        else:
            raise ValueError(f"未知的快捷鍵：{target}")
        if key:
            _check_hotkey(key)
            owner = self.hotkey_owner(key, skip=target)
            if owner:
                raise ValueError(f"{key.upper()} 已經給了「{owner}」，先把那邊改掉")
        with self._voice_lock:
            if kind == "global":
                self._set_global_hotkey(name, key)
                self._save_prefs()
            else:
                self.voices.set_hotkey(name, key)
        if self.on_hotkeys_changed:
            try:
                self.on_hotkeys_changed()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        self.push_state()

    def pause_hotkeys(self, on: bool):
        """錄新快捷鍵時先停用全部快捷鍵；網頁關掉沒通知的話 20 秒後自己恢復。"""
        self._hotkeys_paused_until = time.monotonic() + 20 if on else 0.0

    @property
    def hotkeys_paused(self) -> bool:
        return time.monotonic() < self._hotkeys_paused_until

    # ================= 個人偏好 =================
    def load_prefs(self):
        """啟動時套用上次的監聽設定；打不開（例如耳機沒插）就略過並提示。"""
        if not self.prefs_path or not self.prefs_path.exists():
            return
        try:
            p = json.loads(self.prefs_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.setup_done = bool(p.get("setup_done"))
        for k, val in (p.get("hotkeys") or {}).items():
            if k in GLOBAL_HOTKEYS and isinstance(val, str):
                self._set_global_hotkey(k, val)
        if "monitor_volume" in p:
            self.player.set_monitor_volume(float(p["monitor_volume"]))
        if "main_volume" in p:
            self.player.set_main_volume(max(0.0, min(2.0, float(p["main_volume"]))))
        if "auto_level" in p and hasattr(self.player, "set_auto_level"):
            self.player.set_auto_level(bool(p["auto_level"]))
        if p.get("monitor_device"):
            self.player.monitor_device = p["monitor_device"]
        if p.get("language") in LANGUAGES:
            self.set_language(p["language"])
        if p.get("monitor"):
            try:
                self.player.set_monitor(True)
            except Exception as e:  # noqa: BLE001
                self.log("error", f"沒辦法打開側音：{e}")

    def _save_prefs(self):
        if not self.prefs_path:
            return
        self.prefs_path.parent.mkdir(parents=True, exist_ok=True)
        data = read_prefs(self.prefs_path)
        data.update({"monitor": self.player.monitor is not None, "monitor_volume": self.player.monitor_volume,
                     "monitor_device": self.player.monitor_device,
                     "main_volume": self.player.main_volume,
                     "auto_level": getattr(self.player, "auto_level", True),
                     "output_device": getattr(self.player, "output_choice", "auto"),
                     "language": self.cfg.tts.text_lang, "setup_done": self.setup_done,
                     "hotkeys": self.global_hotkeys()})
        if self.capture is not None:
            data["input_device"] = self.capture.choice
        self.prefs_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # ================= 回呼 =================
    def _on_utterance(self, utt):
        if self.mode == "rvc" and self.output == "file":
            self._record_rvc(utt)
            return
        if self.pipeline and self.mode == "clone":
            cur = self.voices.current
            if not cur or not cur.has_gsv:
                self.log("error", "還沒有可以語音克隆的聲音，先匯入一個")
                return
            if self.output == "file":
                utt.save = self._save_clone_take
            self.pipeline.submit(utt)

    def _on_recording(self, recording: bool):
        self._recording = recording
        if self.mode == "clone":
            self.set_status("recording" if recording else (self.pipeline.status if self.pipeline else "idle"))
        elif self.mode == "rvc" and self.output == "file" and self.status not in ("loading", "error"):
            self.set_status("recording" if recording else self._idle_status())

    def _on_segmenter_error(self, msg: str):
        self.log("error", msg)
        self.push_state()

    def _on_pipeline_event(self, ev: dict):
        if ev.get("type") == "status" and (self.mode != "clone" or self._recording):
            return  # 錄音中的狀態優先顯示
        if ev.get("type") == "rewrite_down":
            from .rewrite import NEED_OLLAMA
            self.cfg.rewrite.enabled = False
            self.rewrite_error = "連不到 Ollama，已自動關掉。" + NEED_OLLAMA
            self.log("error", self.rewrite_error)
            self.push_state()
            return
        self.emit(ev)

    def _on_rvc_audio(self, sr: int, pcm: np.ndarray):
        if self.mode == "rvc":
            self.player.push(sr, pcm)
            self.player.trim(0.6)  # 推論跟不上時丟掉舊的，避免延遲越積越多

    def _on_rvc_event(self, ev: dict):
        if ev.get("type") == "rvc_disconnected":
            self.backends["rvc"] = "down"
            self.rvc.loaded_key = None
            if self.mode == "rvc":
                self.set_status("error")
                self.log("error", "RVC 伺服器連線中斷，按「重新連線」再試")
            self.push_state()
        else:
            self.emit(ev)


HOTKEY_LABELS = {"ptt_key": "按住說話", "toggle_mode": "切換模式", "next_voice": "換下一個聲音",
                 "toggle_raw": "原始聲音開關",
                 "cancel": "停止播放", "toggle_rewrite": "AI 整理句子開關"}


def _check_hotkey(key: str):
    """keyboard 認不得的鍵名先擋下來（沒裝 keyboard 的環境就不檢查）。"""
    try:
        import keyboard
    except Exception:  # noqa: BLE001
        return
    try:
        keyboard.parse_hotkey(key)
    except (ValueError, KeyError) as e:
        raise ValueError(f"這個鍵不能當快捷鍵：{key.upper()}") from e
