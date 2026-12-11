"""語音克隆管線：STT → (LLM 整理句子) → TTS → 播放。每個階段一條執行緒，用佇列連接。"""
from __future__ import annotations

import csv
import queue
import re
import threading
import time
from pathlib import Path

from opencc import OpenCC

from .segmenter import Utterance

_to_simplified = OpenCC("t2s")
_KANA_HANGUL = re.compile(r"[぀-ヿ가-힯]")


class Pipeline:
    def __init__(self, stt, tts, player, voices, cfg, rewriter=None, emit=None):
        self.stt, self.tts, self.player = stt, tts, player
        self.voices, self.cfg, self.rewriter = voices, cfg, rewriter
        self.emit = emit or _print_event
        self.rewrite_enabled = cfg.rewrite.enabled and rewriter is not None
        self.q_utt: "queue.Queue[Utterance]" = queue.Queue()
        self.q_text: "queue.Queue[tuple[Utterance, str]]" = queue.Queue()
        self.cancel = threading.Event()
        self.busy = {"stt": False, "tts": False}
        self._pending_voice = None
        self._voice_lock = threading.Lock()
        self._log_path = Path(cfg.pipeline.log_dir) / "latency.csv"
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._started = False

    # ---------- 外部介面 ----------
    def start(self):
        if self._started:
            return
        self._started = True
        threading.Thread(target=self._stt_worker, name="stt", daemon=True).start()
        threading.Thread(target=self._tts_worker, name="tts", daemon=True).start()

    def submit(self, utt: Utterance):
        """Segmenter 的 callback。排隊太多就丟最舊的。"""
        self._put_bounded(self.q_utt, utt)

    def say(self, text: str, out=None, on_done=None, save=None):
        """跳過 STT，直接用目前的聲音唸一段文字（介面的試唸框）。
        out：播到這裡而不是主輸出；on_done(ok, 錯誤訊息)：合成完呼叫；save：不播放，整段合成完存起來。"""
        now = time.perf_counter()
        import numpy as np
        utt = Utterance(audio=np.zeros(0, np.float32), t_start=now, t_end=now, out=out, on_done=on_done,
                        save=save, text=text)
        utt.timings["stt"] = 0.0
        self.emit({"type": "log", "kind": "you", "seq": utt.seq, "text": text, "typed": True})
        self._put_bounded(self.q_text, (utt, self._prepare(text)))

    def cancel_current(self, quiet: bool = False):
        self.cancel.set()
        _drain(self.q_text)
        self.player.clear()
        if not quiet:
            self.emit({"type": "log", "kind": "info", "text": "已停止播放"})

    def set_voice(self, voice):
        with self._voice_lock:
            self._pending_voice = voice   # 交給 TTS 執行緒去換，避免跟合成搶

    def switch_voice(self, key: str | None = None):
        v = self.voices.next() if key is None else self.voices.select(key)
        self.set_voice(v)
        self.emit({"type": "log", "kind": "info", "text": f"切換成 {v.name}"})

    def toggle_rewrite(self, value: bool | None = None):
        if self.rewriter is None:
            self.emit({"type": "log", "kind": "error",
                       "text": "AI 整理句子未啟用：config.yaml 的 rewrite.enabled 設 true 後重開"})
            return
        self.rewrite_enabled = (not self.rewrite_enabled) if value is None else bool(value)
        self.emit({"type": "log", "kind": "info", "text": f"AI 整理句子{'開' if self.rewrite_enabled else '關'}"})

    @property
    def status(self) -> str:
        if self.busy["tts"] or self.player.is_playing:
            return "speaking"
        if self.busy["stt"] or not self.q_utt.empty():
            return "transcribing"
        return "idle"

    # ---------- workers ----------
    def _prepare(self, text: str) -> str:
        """送 GPT-SoVITS 前轉簡體。只限中文；日文、韓文轉了漢字會變錯字。"""
        lang = self.cfg.tts.text_lang
        if not self.cfg.tts.to_simplified or lang not in ("zh", "all_zh", "auto"):
            return text
        if lang == "auto" and _KANA_HANGUL.search(text):
            return text
        return _to_simplified.convert(text)

    def _stt_worker(self):
        while True:
            utt = self.q_utt.get()
            self.busy["stt"] = True
            self.emit({"type": "status", "status": "transcribing"})
            try:
                t0 = time.perf_counter()
                try:
                    text = self.stt.transcribe(utt.audio)
                except Exception as e:  # noqa: BLE001
                    self.emit({"type": "log", "kind": "error", "text": f"STT 錯誤：{e}"})
                    continue
                utt.timings["stt"] = time.perf_counter() - t0
                if not text:
                    why = getattr(self.stt, "last_reject", "") or "沒聽到內容"
                    self.emit({"type": "log", "kind": "info", "seq": utt.seq, "text": f"{why}，略過"})
                    continue
                self.emit({"type": "log", "kind": "you", "seq": utt.seq, "text": text})
                if self.rewrite_enabled:
                    t1 = time.perf_counter()
                    new = self.rewriter.rewrite(text, self.cfg.tts.text_lang)
                    utt.timings["rewrite"] = time.perf_counter() - t1
                    if new is None and getattr(self.rewriter, "down", False):
                        self.rewrite_enabled = False      # Ollama 被關掉了：不要每句都白等
                        self.emit({"type": "rewrite_down"})
                    if new and new != text:
                        self.emit({"type": "log", "kind": "rewrite", "seq": utt.seq, "text": new})
                        text = new
                utt.text = text
                self._put_bounded(self.q_text, (utt, self._prepare(text)))
            finally:
                self.busy["stt"] = False
                self._emit_status()

    def _tts_worker(self):
        while True:
            utt, text = self.q_text.get()
            self._apply_pending_voice()
            self.cancel.clear()
            if utt.save is not None:
                self._save_take(utt, text)
                continue
            self.busy["tts"] = True
            t0 = time.perf_counter()
            first = None
            out = utt.out or self.player
            try:
                for sr, pcm in self.tts.stream(text, self.cancel):
                    if first is None:
                        first = time.perf_counter()
                        utt.timings["tts_first"] = first - t0
                        utt.timings["total_first"] = first - utt.t_end
                        self.emit({"type": "status", "status": "speaking"})
                    out.push(sr, pcm)
            except Exception as e:  # noqa: BLE001
                self.emit({"type": "log", "kind": "error", "text": f"TTS 錯誤：{e}"})
                _notify(utt, False, f"合成失敗：{e}")
                continue
            finally:
                self.busy["tts"] = False
            _notify(utt, first is not None, "" if first is not None else "GPT-SoVITS 沒有回傳聲音")
            utt.timings["tts_total"] = time.perf_counter() - t0
            if first is not None:
                t = utt.timings
                self.emit({"type": "log", "kind": "speak", "seq": utt.seq, "voice": self.tts.voice.name,
                           "latency": {k: round(v, 2) for k, v in t.items()}})
                self._log(utt, text)
            threading.Thread(target=self._idle_when_done, daemon=True).start()

    def _save_take(self, utt: Utterance, text: str):
        """「存成音檔」：不串流、整段合成（品質比串流好），交給 utt.save 存檔，不播放。"""
        self.busy["tts"] = True
        self._emit_status()
        t0 = time.perf_counter()
        try:
            sr, pcm = self.tts.synth(text, self.cancel, streaming_mode=0)
            if self.cancel.is_set():
                return
            if not len(pcm):
                raise RuntimeError("GPT-SoVITS 沒有回傳聲音")
            utt.save(sr, pcm, utt.text or text, self.tts.voice, utt.seq)
        except Exception as e:  # noqa: BLE001
            self.emit({"type": "log", "kind": "error", "text": f"產生音檔失敗：{e}"})
        finally:
            utt.timings["tts_total"] = time.perf_counter() - t0
            self.busy["tts"] = False
            self._emit_status()

    # ---------- helpers ----------
    def _emit_status(self):
        self.emit({"type": "status", "status": self.status})

    def _idle_when_done(self):
        deadline = time.time() + 60
        while self.player.is_playing and time.time() < deadline:
            time.sleep(0.05)
        self._emit_status()

    def _apply_pending_voice(self):
        with self._voice_lock:
            v, self._pending_voice = self._pending_voice, None
        if v is not None:
            try:
                self.tts.set_voice(v)
            except Exception as e:  # noqa: BLE001
                self.emit({"type": "log", "kind": "error", "text": f"切換聲音失敗：{e}"})

    def _put_bounded(self, q: queue.Queue, item):
        while q.qsize() >= self.cfg.pipeline.max_pending:
            try:
                q.get_nowait()
                self.emit({"type": "log", "kind": "info", "text": "太多句子在排隊，丟掉最舊的一句"})
            except queue.Empty:
                break
        q.put(item)

    def _log(self, utt: Utterance, text: str):
        new = not self._log_path.exists()
        with self._log_path.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "seq", "voice", "audio_s", "stt", "rewrite", "tts_first", "total_first", "tts_total", "text"])
            t = utt.timings
            w.writerow([
                time.strftime("%Y-%m-%d %H:%M:%S"), utt.seq, self.voices.current_key, f"{utt.duration:.2f}",
                f"{t.get('stt', 0):.3f}", f"{t.get('rewrite', 0):.3f}", f"{t.get('tts_first', 0):.3f}",
                f"{t.get('total_first', 0):.3f}", f"{t.get('tts_total', 0):.3f}", text,
            ])


def _print_event(ev: dict):
    if ev.get("type") == "log":
        print(f"[{ev.get('kind')}] {ev.get('text', '')} {ev.get('latency', '')}", flush=True)


def _notify(utt: Utterance, ok: bool, err: str):
    if utt.on_done is None:
        return
    try:
        utt.on_done(ok, err)
    except Exception as e:  # noqa: BLE001 — 回呼出錯不能弄掛 TTS 執行緒
        print(f"[TTS] on_done 出錯：{e}", flush=True)


def _drain(q: queue.Queue):
    while True:
        try:
            q.get_nowait()
        except queue.Empty:
            return
