"""控制中心：兩種模式共用麥克風與播放器，由這裡決定音訊往哪送，並把狀態推給網頁介面。

  clone（語音克隆）：麥克風 → Segmenter → Whisper →（LLM 整理句子）→ GPT-SoVITS → 播放
  rvc  （即時變聲）：麥克風 → RVC 橋接伺服器 → 播放
  音效板（ctl/soundboard.py）：上傳或網址下載的音檔 → 草稿（RVC 整段推論好幾個聲音版本）→ 加入；
    按下按鈕 → player.play_fx() 混進送到 Discord 的輸出（兩種模式都能用）
  原始聲音（raw）：不套任何變聲，另一路麥克風（輸出的取樣率）直接送到 VB-Cable；兩種模式都能開，
    開著時麥克風不送進語音克隆／即時變聲，選任何一個聲音就關掉
  輸出方式「存成音檔」（output = "file"）：不播放，產生的聲音存進 data/takes 給使用者下載
    clone：每一句（講的或打字的）不串流、整段合成 → 存檔
    rvc  ：按著錄一段（Segmenter 強制按住說話，最長 RECORD_MAX_S）→ RVC 整段推論 → 存檔（留著原始錄音）

這個檔案是模式、聲音、設定與事件；音效板、存成音檔、裝置、快捷鍵在 app/ctl/ 的 mixin 裡（狀態都在 __init__ 建立）。
"""
from __future__ import annotations

import collections
import json
import queue
import threading
import time
import traceback
from pathlib import Path

import numpy as np

from .ctl.devices import DevicesMixin
from .ctl.hotkeys import GLOBAL_HOTKEYS, HOTKEY_LABELS, HotkeysMixin  # noqa: F401
from .ctl.soundboard import UVR_MODEL, SoundboardMixin, clamp_pitch, parse_time  # noqa: F401
from .ctl.takes import TakesMixin
from .pipeline import Pipeline
from .segmenter import Segmenter

MODES = ("clone", "rvc")
MODE_NAMES = {"clone": "語音克隆", "rvc": "即時變聲"}
NO_CLONE = "這個版本只有即時變聲，沒有語音克隆"
RVC_VOICE_KEYS = {"pitch", "formant", "index_rate"}
RVC_GLOBAL_KEYS = {"f0method", "threshold", "rms_mix_rate", "block_time", "denoise"}
# 說的語言：同時決定 Whisper 辨識語言與 GPT-SoVITS 的 text_lang（zh、ja 在 GPT-SoVITS 裡可以夾英文）
LANGUAGES = ("zh", "en", "ja", "ko", "yue", "auto")
OUTPUTS = ("live", "file")     # 即時播放 / 存成音檔
RECORD_MAX_S = 600             # 即時變聲「存成音檔」一段最長 10 分鐘


def read_prefs(path) -> dict:
    """data/prefs.json：介面上選的裝置與監聽設定。main.py 啟動時先讀，用來開對的裝置。"""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return {}


class Controller(SoundboardMixin, TakesMixin, DevicesMixin, HotkeysMixin):
    def __init__(self, cfg, voices, player, *, stt_factory, tts, rvc_factory, rewriter=None, emit=None,
                 engines=None, prefs_path=None, sounds=None, takes=None, clone_available=True):
        self.cfg, self.voices, self.player = cfg, voices, player
        self.clone_available = clone_available     # False =「只有即時變聲」的打包版（沒有 engines/gpt-sovits）
        self.prefs_path = Path(prefs_path) if prefs_path else None   # 介面上的個人偏好（裝置、監聽）
        self.capture = None                        # main.py 設定；換麥克風用
        self.engines = engines or {}               # {"gsv": Engine, "rvc": Engine}，沒有就走手動 .bat
        self.on_voices_changed = None              # main.py 用來重新註冊快捷鍵
        self.on_hotkeys_changed = None             # 介面上改了快捷鍵時，main.py 全部重新註冊
        self.hotkeys_enabled = True                # 全部快捷鍵開關（存在 prefs.json）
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
        self.raw = False                            # 原始聲音：麥克風原音直接送出去（不記住，main.py 每次啟動都打開）
        self._raw = None                            # 開著時的收音串流（audio_io.Passthrough）
        self.passthrough_factory = None             # 測試時換成假的；None = audio_io.Passthrough
        self._dev_lock = threading.RLock()          # 換裝置、插拔後重新打開裝置，一次一個
        self.devices_rev = 0                        # 裝置清單變了就加一，前端看到不一樣就重新抓清單
        self.pa_reinit = None                       # 測試時換成假的；None = audio_io.reinit_portaudio
        self._fx_token = 0
        self.convert_state: dict = {}               # 新增音效的來源：網址下載中 running / 下載好或上傳好 ready / fail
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
                "denoise": c.rvc.denoise,
                "block_time": c.rvc.block_time,
                "hotkeys_enabled": self.hotkeys_enabled,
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

    def _reset_level(self):
        """自動平衡音量：換了聲音就重新估計（每個聲音本來的大小聲差很多）。"""
        f = getattr(self.player, "reset_level", None)
        if f:
            f()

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
            elif k == "denoise":                   # 麥克風的事，跟聲音無關：記住
                c.rvc.denoise = bool(val)
                rvc_params[k] = c.rvc.denoise
                self._save_prefs()
            elif k == "hotkeys_enabled":
                self.set_hotkeys_enabled(bool(val))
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
        if "denoise" in p:
            self.cfg.rvc.denoise = bool(p["denoise"])
        if "hotkeys_enabled" in p:
            self.hotkeys_enabled = bool(p["hotkeys_enabled"])
            self.segmenter.hotkeys_enabled = self.hotkeys_enabled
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
                     "denoise": self.cfg.rvc.denoise,
                     "hotkeys_enabled": self.hotkeys_enabled,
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
