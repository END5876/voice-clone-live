"""voice-clone-live

兩種模式，在網頁介面（預設 http://127.0.0.1:8765）或快捷鍵切換：
  語音克隆：你講話 → Whisper → (LLM 整理句子) → GPT-SoVITS 合成選定的聲音 → VB-Cable → Discord
  即時變聲：你講話 → RVC 只換音色 → VB-Cable → Discord

用法：
    python main.py                 # 用 config.yaml
    python main.py --mode clone    # 用語音克隆模式啟動（預設是即時變聲）
    python main.py --voice xiaoming
    python main.py --no-browser
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent

if sys.platform == "win32":
    os.system("")  # 啟用 ANSI
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--mode", choices=["clone", "rvc"])
    ap.add_argument("--voice")
    ap.add_argument("--port", type=int)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    os.chdir(ROOT)                      # 設定檔、voices、data 都相對於專案資料夾，從捷徑啟動也不會找錯
    if not str(ROOT).isascii():
        print(f"\n[錯誤] 資料夾路徑有中文或特殊字元：{ROOT}\n"
              "RVC 在這種路徑下會讀不到模型。請把整個資料夾搬到純英文路徑，例如 D:\\voice-clone-live，再重新開啟。\n")
        sys.exit(1)

    import uvicorn

    from app.audio_io import AudioCapture
    from app.config import Config
    from app.controller import Controller, read_prefs
    from app.engines import build_engines
    from app.player import Player
    from app.rewrite import Rewriter
    from app.rvc_client import RVCClient
    from app.sounds import SoundBank
    from app.tts_client import TTSClient
    from app.voices import VoiceBank
    from app.web import EventHub, create_app

    cfg = Config.load(args.config)
    if args.port:
        cfg.app.web_port = args.port
    url = f"http://{cfg.app.web_host}:{cfg.app.web_port}"
    if _already_running(url):
        # 再點一次捷徑：不要開第二份（連接埠被佔用會失敗），打開原本那份的網頁就好
        print(f"voice-clone-live 已經開著了，打開 {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return
    _clear_convert("data/convert")      # 一定要在上面那個檢查之後：已經開著的那份可能正在用這個資料夾

    voices = VoiceBank(cfg.voices.dir, args.voice or cfg.voices.default, overrides_path="data/overrides.json",
                       trash_dir="data/trash")
    print(f"[聲音] 共 {len(voices.voices)} 位：" + ("、".join(
        f"{v.name}（{'克隆' if v.has_gsv else ''}{'/' if v.has_gsv and v.has_rvc else ''}{'變聲' if v.has_rvc else ''}）"
        for v in voices.voices.values()) or "還沒有，可以在介面上匯入"))
    for k, why in voices.problems.items():
        print(f"[聲音] {k} 不能用：{why}")
    engines = build_engines(cfg)

    def make_stt():
        from app.stt import STT
        return STT(cfg.stt)

    hub = EventHub()

    def emit(ev: dict):
        hub.publish(ev)
        if ev.get("type") == "log":
            extra = f"  {ev['latency']}" if ev.get("latency") else ""
            print(f"[{ev.get('kind')}] {ev.get('text') or ev.get('voice', '')}{extra}", flush=True)

    # 介面上選過的裝置優先；打不開（拔掉了、沒裝 VB-Cable）就退回預設，程式照樣開起來，錯誤顯示在介面上
    prefs = read_prefs("data/prefs.json")
    startup_errors = []
    out_choice = prefs.get("output_device") or cfg.audio.output_device
    try:
        player = Player(out_choice, None, cfg.audio.monitor_volume)
    except Exception as e:  # noqa: BLE001
        startup_errors.append(f"打不開輸出裝置（送到 Discord 的那個），改用系統預設：{e}")
        try:
            player = Player(None, None, cfg.audio.monitor_volume)
        except Exception as e2:  # noqa: BLE001 — 這台電腦沒有任何播放裝置
            startup_errors.append("找不到任何播放裝置，現在講話不會出聲。安裝 VB-CABLE 或插上耳機後，"
                                  f"把這個程式關掉再開一次（{e2}）")
            player = Player(out_choice, None, cfg.audio.monitor_volume, silent=True)
    player.monitor_device = prefs.get("monitor_device") or cfg.audio.monitor_device or "default"
    ctrl = Controller(
        cfg, voices, player,
        stt_factory=make_stt,
        tts=TTSClient(cfg.tts),
        rvc_factory=lambda **kw: RVCClient(cfg.rvc, **kw),
        rewriter=Rewriter(cfg.rewrite),
        emit=emit,
        engines=engines,
        prefs_path="data/prefs.json",
        sounds=SoundBank("data/sounds"),
        takes=SoundBank("data/takes", index="takes.json", normalize=False),   # 「存成音檔」：照原本音量
    )

    in_choice = prefs["input_device"] if "input_device" in prefs else cfg.audio.input_device
    try:
        capture = AudioCapture(in_choice, cfg.audio.sample_rate)
        capture.start()
    except Exception as e:  # noqa: BLE001
        capture = AudioCapture(None, cfg.audio.sample_rate)
        try:
            if in_choice in (None, "", "default"):   # 本來就是系統預設，不用再試一次
                raise e
            startup_errors.append(f"打不開麥克風「{in_choice}」，改用系統預設：{e}")
            capture.start()
        except Exception as e2:  # noqa: BLE001 — 沒插麥克風：介面照樣開，錯誤顯示在介面上
            startup_errors.append("找不到麥克風。插上麥克風後，把這個程式關掉再開一次"
                                  f"（{e2}）")
    ctrl.capture = capture
    try:
        from app.audio_io import has_vb_cable
        ctrl.cable_installed = has_vb_cable()      # 沒裝的話介面頂端常駐提示
    except Exception as e:  # noqa: BLE001
        print(f"[裝置] 查 VB-Cable 失敗：{e}", flush=True)
    player.start()
    ctrl.run_dispatcher(capture.frames)
    for msg in startup_errors:
        ctrl.log("error", msg)
    ctrl.set_mode(args.mode or cfg.app.default_mode)
    ctrl.load_prefs()
    ctrl.start_voice_watch()

    # 快捷鍵（打遊戲時不用切到瀏覽器）；聲音有增減時重新註冊
    hotkeys = Hotkeys(ctrl, cfg.hotkeys)
    hotkeys.register()
    ctrl.on_voices_changed = hotkeys.register_voices
    ctrl.on_hotkeys_changed = hotkeys.register_all

    print("\n" + "=" * 60)
    print(f"  介面：{url}")
    print("  Discord 的輸入裝置請選「CABLE Output」（A/B 版是 CABLE-A Output）")
    print("  關掉這個視窗就會結束，GPT-SoVITS / RVC 也會一起關掉")
    print("=" * 60 + "\n", flush=True)
    if cfg.app.open_browser and not args.no_browser:
        threading.Timer(1.2, webbrowser.open, args=(url,)).start()

    try:
        uvicorn.run(create_app(ctrl, hub), host=cfg.app.web_host, port=cfg.app.web_port, log_level="warning")
    finally:
        capture.stop()
        player.close()
        ctrl.rvc.close()
        for eng in engines.values():
            eng.stop()


def _clear_convert(path) -> None:
    """清掉上次留下的音效轉換暫存（下載好還沒裁剪就關掉程式、下載失敗的半截檔案）。
    重開後轉換狀態是空的，這些檔案已經用不到了。"""
    import shutil
    p = Path(path)
    if p.exists():
        shutil.rmtree(p, ignore_errors=True)


def _already_running(url: str) -> bool:
    """這個連接埠上是不是已經有一份 voice-clone-live 在跑（不是別的程式佔用）。"""
    import json
    import urllib.request
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 本機不走系統 proxy
        with opener.open(url + "/api/state", timeout=1.5) as r:
            return json.loads(r.read()).get("type") == "state"
    except Exception:  # noqa: BLE001 — 連不上、不是我們的程式都算沒有
        return False


class Hotkeys:
    def __init__(self, ctrl, cfg):
        self.ctrl, self.cfg = ctrl, cfg
        self.kb = None
        self.handles: list = []
        self._warned: set = set()          # 同一個衝突只提示一次
        self._lock = threading.Lock()

    def register(self):
        try:
            import keyboard
            self.kb = keyboard
        except Exception as e:  # noqa: BLE001
            print(f"[快捷鍵] 無法註冊：{e}（介面仍可使用）")
            self.kb = None
            return
        self.register_all()

    def register_voices(self):
        self.register_all()

    def register_all(self):
        """全域快捷鍵＋各聲音的快捷鍵全部重新註冊（介面上改了鍵、聲音增減時）。
        同一個鍵設給兩個地方時只留第一個並提示。按住說話不在這裡（segmenter 自己看按鍵狀態）。"""
        if not self.kb:
            return
        with self._lock:
            for h in self.handles:
                try:
                    self.kb.remove_hotkey(h)
                except (KeyError, ValueError):
                    pass
            self.handles = []
            hk = self.cfg
            used = {self.ctrl.cfg.segmenter.ptt_key: "按住說話"}
            for name, fn, label in (("cancel", self.ctrl.cancel, "停止播放"),
                                    ("toggle_rewrite", self.ctrl.toggle_rewrite, "AI 整理句子開關"),
                                    ("next_voice", self.ctrl.next_voice, "換下一個聲音"),
                                    ("toggle_mode", self.ctrl.toggle_mode, "切換模式")):
                self._add(getattr(hk, name), label, used, fn)
            for v in list(self.ctrl.voices.voices.values()):
                self._add(v.hotkey, v.name, used, self.ctrl.select_voice, (v.key,))

    def _add(self, key, label, used, fn, args=()):
        if not key:
            return
        if key in used:
            if (label, key, used[key]) not in self._warned:
                self._warned.add((label, key, used[key]))
                self.ctrl.log("error", f"{label} 的快捷鍵 {key.upper()} 已經給了「{used[key]}」，"
                                       f"到「設定 → 快捷鍵」換一個")
            return
        try:
            self.handles.append(self.kb.add_hotkey(key, _safe(fn, self.ctrl), args=args))
            used[key] = label
        except (ValueError, KeyError) as e:
            self.ctrl.log("error", f"{label} 的快捷鍵 {key.upper()} 無法使用：{e}")


def _safe(fn, ctrl):
    """快捷鍵觸發的錯誤（例如這個聲音沒有目前模式的素材）顯示在介面上，不要讓執行緒噴錯。"""
    def run(*a):
        if ctrl.hotkeys_paused:            # 介面上正在錄新的快捷鍵
            return
        try:
            fn(*a)
        except (ValueError, KeyError) as e:
            ctrl.log("error", str(e))
    return run


if __name__ == "__main__":
    main()
