"""voice-clone-live

兩種模式，在網頁介面（預設 http://127.0.0.1:8765）或快捷鍵切換：
  語音克隆：你講話 → Whisper → (LLM 整理句子) → GPT-SoVITS 合成選定的聲音 → VB-Cable → Discord
  即時變聲：你講話 → RVC 只換音色 → VB-Cable → Discord

用法：
    python main.py                 # 用 config.yaml
    python main.py --mode clone    # 用語音克隆模式啟動（預設是即時變聲）
    python main.py --voice xiaoming
    python main.py --no-browser    # 不開視窗（測試、除錯用）

平常是雙擊「變聲裊器.exe」：用 runtime 裡的 pythonw.exe 執行這個檔，沒有主控台，紀錄寫在 logs 資料夾的 app.log，
介面開在 Edge 的應用程式視窗，關掉視窗就結束（app/desktop.py）。start.bat 是有主控台的除錯版。
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent

GUI = sys.stdout is None             # pythonw（雙擊 exe）：沒有主控台

if sys.platform == "win32" and not GUI:
    os.system("")  # 啟用 ANSI（沒有主控台時不能叫，會閃一個黑色視窗）
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass


def main():
    try:
        _main()
    except SystemExit:
        raise
    except BaseException:  # noqa: BLE001 — 沒有主控台時使用者看不到 traceback，至少跳個對話框
        traceback.print_exc()
        if GUI:
            from app.desktop import message_box
            from app.report import crash_report, reveal
            path = crash_report(ROOT)
            if path is None:
                message_box("程式出錯關掉了。\n\n原因寫在 logs\\app.log，可以把整個 logs 資料夾傳給提供程式的人。")
            else:
                message_box(f"程式出錯關掉了。\n\n已經把紀錄打包成「{path.name}」，按確定後會打開它所在的資料夾，"
                            "把這個檔案傳給提供程式的人。")
                try:
                    reveal(path)
                except Exception:  # noqa: BLE001
                    pass
        raise


def _main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--mode", choices=["clone", "rvc"])
    ap.add_argument("--voice")
    ap.add_argument("--port", type=int)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    os.chdir(ROOT)                      # 設定檔、voices、data 都相對於專案資料夾，從捷徑啟動也不會找錯
    # 附在包裡的 ffmpeg：引擎和 yt-dlp 會從 PATH 找它，別人的電腦上通常沒有裝
    os.environ["PATH"] = str(ROOT / "engines" / "ffmpeg") + os.pathsep + os.environ.get("PATH", "")
    from app import desktop
    if not str(ROOT).isascii():
        msg = (f"資料夾路徑有中文或特殊字元：\n{ROOT}\n\n"
               "變聲引擎在這種路徑下會讀不到模型。請把整個資料夾搬到純英文路徑，例如 D:\\voice-clone-live，再重新打開。")
        print(f"\n[錯誤] {msg}\n")
        if GUI:
            desktop.message_box(msg)
        sys.exit(1)

    from app.audio_io import AudioCapture
    from app.config import Config
    from app.controller import Controller, read_prefs
    from app.engines import build_engines, clone_installed
    from app.player import Player
    from app.rewrite import Rewriter
    from app.rvc_client import RVCClient
    from app.sounds import SoundBank
    from app.tts_client import TTSClient
    from app.update import Updater
    from app.voices import VoiceBank
    from app.web import EventHub, create_app

    cfg = Config.load(args.config)
    if args.port:
        cfg.app.web_port = args.port
    url = f"http://{cfg.app.web_host}:{cfg.app.web_port}"
    show_window = cfg.app.open_browser and not args.no_browser
    if not desktop.single_instance(cfg.app.web_port):
        # 再點一次捷徑：不要開第二份，把原本那份的視窗拉到前面（還在啟動的話等它好）。
        # 原本那份正在結束（剛關掉視窗又馬上點）的話，等它結束就接手自己開起來
        deadline = time.monotonic() + 120
        while True:
            if _already_running(url):
                print(f"{desktop.APP_NAME} 已經開著了，打開 {url}")
                if show_window:
                    desktop.open_window(url)
                return
            if desktop.take_over(500):
                break
            if time.monotonic() > deadline:
                msg = (f"上一次開的{desktop.APP_NAME}還沒完全關掉，等了 2 分鐘還是一樣。\n\n"
                       "請重新開機再試一次。")
                print(f"\n[錯誤] {msg}\n")
                if GUI:
                    desktop.message_box(msg)
                sys.exit(1)
    elif _already_running(url):
        print(f"{desktop.APP_NAME} 已經開著了，打開 {url}")
        if show_window:
            desktop.open_window(url)
        return
    if not desktop.port_free(cfg.app.web_host, cfg.app.web_port):
        msg = (f"連接埠 {cfg.app.web_port} 被別的程式佔用了，打不開。\n\n"
               "重新開機再試一次；還是不行的話，請提供程式的人幫忙改 config.yaml 的 web_port。")
        print(f"\n[錯誤] {msg}\n")
        if GUI:
            desktop.message_box(msg)
        sys.exit(1)
    if GUI:
        desktop.redirect_output("logs")  # 一定要在上面那些檢查之後：不然會蓋掉開著的那份的紀錄
    _clear_convert("data/convert")      # 一定要在上面那個檢查之後：已經開著的那份可能正在用這個資料夾

    import uvicorn

    voices = VoiceBank(cfg.voices.dir, args.voice or cfg.voices.default, overrides_path="data/overrides.json",
                       trash_dir="data/trash")
    print(f"[聲音] 共 {len(voices.voices)} 位：" + ("、".join(
        f"{v.name}（{'克隆' if v.has_gsv else ''}{'/' if v.has_gsv and v.has_rvc else ''}{'變聲' if v.has_rvc else ''}）"
        for v in voices.voices.values()) or "還沒有，可以在介面上匯入"))
    for k, why in voices.problems.items():
        print(f"[聲音] {k} 不能用：{why}")
    engines = build_engines(cfg)
    gpu = _check_gpu(engines)
    clone_ok = clone_installed(cfg)
    if not clone_ok:
        print("[版本] 只有即時變聲（沒有 engines\\gpt-sovits）")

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
            player.output_choice = out_choice      # 記住選的，插上之後自動換回去（rescan_devices）
        except Exception as e2:  # noqa: BLE001 — 這台電腦沒有任何播放裝置
            startup_errors.append("找不到任何播放裝置，現在講話不會出聲。插上耳機就會自動接上；"
                                  f"安裝 VB-CABLE 的話裝完要重開機（{e2}）")
            player = Player(out_choice, None, cfg.audio.monitor_volume, silent=True)
    player.monitor_device = prefs.get("monitor_device") or cfg.audio.monitor_device or "default"
    ctrl = Controller(
        cfg, voices, player,
        stt_factory=make_stt,
        tts=TTSClient(cfg.tts),
        rvc_factory=lambda **kw: RVCClient(cfg.rvc, **kw),
        rewriter=Rewriter(cfg.rewrite) if clone_ok else None,   # AI 整理句子只有語音克隆用得到
        emit=emit,
        engines=engines,
        prefs_path="data/prefs.json",
        sounds=SoundBank("data/sounds"),
        takes=SoundBank("data/takes", index="takes.json", normalize=False),   # 「存成音檔」：照原本音量
        clone_available=clone_ok,
    )

    in_choice = prefs["input_device"] if "input_device" in prefs else cfg.audio.input_device
    try:
        capture = AudioCapture(in_choice, cfg.audio.sample_rate)
        capture.start()
    except Exception as e:  # noqa: BLE001
        capture = AudioCapture(None, cfg.audio.sample_rate)
        capture.choice = in_choice                 # 記住選的，插上之後自動換回去（rescan_devices）
        try:
            if in_choice in (None, "", "default"):   # 本來就是系統預設，不用再試一次
                raise e
            startup_errors.append(f"打不開麥克風「{in_choice}」，改用系統預設：{e}")
            capture.start()
        except Exception as e2:  # noqa: BLE001 — 沒插麥克風：介面照樣開，錯誤顯示在介面上
            startup_errors.append(f"找不到麥克風，插上就會自動接上（{e2}）")
    ctrl.capture = capture
    ctrl.gpu = gpu
    try:
        from app.audio_io import has_vb_cable
        ctrl.cable_installed = has_vb_cable()      # 沒裝的話介面頂端常駐提示
    except Exception as e:  # noqa: BLE001
        print(f"[裝置] 查 VB-Cable 失敗：{e}", flush=True)
    player.start()
    ctrl.run_dispatcher(capture.frames)
    for msg in startup_errors:
        ctrl.log("error", msg)
    if not args.voice:                             # 指定了聲音就是要變聲
        ctrl.start_raw()                           # 一定要在 set_mode 之前：變聲不會先漏出去
    mode = args.mode or cfg.app.default_mode
    ctrl.set_mode(mode if clone_ok else "rvc")
    ctrl.load_prefs()
    ctrl.start_voice_watch()
    ctrl.start_device_watch()                      # 插拔麥克風、耳機時自動重新接上

    # 快捷鍵（打遊戲時不用切到瀏覽器）；聲音有增減時重新註冊
    hotkeys = Hotkeys(ctrl, cfg.hotkeys)
    hotkeys.register()
    ctrl.on_voices_changed = hotkeys.register_voices
    ctrl.on_hotkeys_changed = hotkeys.register_all

    print("\n" + "=" * 60)
    print(f"  介面：{url}")
    print("  Discord 的輸入裝置請選「CABLE Output」（A/B 版是 CABLE-A Output）")
    print("  關掉視窗就會結束" + ("" if GUI else "（關掉這個主控台也是）") + "，變聲引擎也會一起關掉")
    print("=" * 60 + "\n", flush=True)

    server = uvicorn.Server(uvicorn.Config(create_app(ctrl, hub, host=cfg.app.web_host), host=cfg.app.web_host, port=cfg.app.web_port,
                                           log_level="warning", timeout_graceful_shutdown=3))
    quitting = threading.Event()
    updating = threading.Event()

    def restart_for_update():
        """更新檔下載好了：結束自己，app/apply_update.py 換好檔會再打開。視窗留著，新版開好網頁會自己接上。"""
        print("[更新] 重新啟動以安裝更新", flush=True)
        updating.set()
        server.should_exit = True
        t = threading.Timer(15, lambda: os._exit(0))    # 怎麼樣都要結束，換檔的在等
        t.daemon = True
        t.start()

    # 一定要在 server.run() 之前：換檔程式看 /api/state 的版本判斷新版有沒有開起來
    ctrl.updater = Updater(on_change=ctrl.push_state, on_restart=restart_for_update, url=url, argv=sys.argv[1:])
    ctrl.updater.start()

    def quit_app():
        print("[視窗] 介面關掉了，結束程式", flush=True)
        server.should_exit = True

    if show_window:
        # 關掉視窗＝結束程式（不在背景執行）。--no-browser（測試、除錯）時不會自己結束
        desktop.open_when_ready(url, lambda: server.started)
        desktop.watch_window_closed(hub.clients, quit_app, quitting.is_set)

    try:
        server.run()
    finally:
        quitting.set()
        # 收尾卡住（音效裝置、背景執行緒）的話行程會一直留著，佔住「只開一份」，下次雙擊就打不開。
        # 最多等 10 秒，之後直接結束（子行程在 Job Object 裡，會一起關掉）
        watchdog = threading.Timer(10, lambda: (print("[結束] 收尾超過 10 秒，直接結束", flush=True), os._exit(0)))
        watchdog.daemon = True
        watchdog.start()
        if not updating.is_set():
            desktop.close_windows()
        ctrl._close_raw()
        capture.stop()
        player.close()
        ctrl.rvc.close()
        for eng in engines.values():
            eng.stop()
        print("[結束] 已關閉", flush=True)
    if GUI:
        os._exit(0)     # 不等其他非 daemon 的執行緒（快捷鍵、掃描聲音…），關視窗就真的結束


def _check_gpu(engines: dict) -> dict:
    """查顯示卡與驅動版本（app/gpu.py）：GTX 16 系列讓 GPT-SoVITS 用全精度；有問題的話介面頂端常駐提示。"""
    from app import gpu as gpumod
    try:
        info = gpumod.check(gpumod.query(), gpumod.engine_cuda(*(e.folder for e in engines.values())))
    except Exception as e:  # noqa: BLE001 — 查不到不影響啟動
        print(f"[顯示卡] 查詢失敗：{e}", flush=True)
        return {}
    if "gsv" in engines:
        engines["gsv"].half = info["fp16"]
    if info["name"]:
        cc = f"，運算能力 {info['cc']}" if info["cc"] else ""
        cuda = f"，引擎 CUDA {info['cuda']}" if info["cuda"] else ""
        half = "" if info["fp16"] else "，語音克隆用全精度"
        print(f"[顯示卡] {info['name']}（驅動 {info['driver']}{cc}{cuda}{half}）", flush=True)
    if info["problem"]:
        print(f"[顯示卡] {info['text']}", flush=True)
    return info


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


CLONE_ONLY_KEYS = ("toggle_rewrite", "toggle_mode")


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
            if not getattr(self.ctrl, "hotkeys_enabled", True):
                return
            hk = self.cfg
            used = {self.ctrl.cfg.segmenter.ptt_key: "按住說話"}
            for name, fn, label in (("cancel", self.ctrl.cancel, "停止播放"),
                                    ("toggle_rewrite", self.ctrl.toggle_rewrite, "AI 整理句子開關"),
                                    ("next_voice", self.ctrl.next_voice, "換下一個聲音"),
                                    ("toggle_raw", self.ctrl.toggle_raw, "原始聲音開關"),
                                    ("toggle_mode", self.ctrl.toggle_mode, "切換模式")):
                if name in CLONE_ONLY_KEYS and not self.ctrl.clone_available:
                    continue          # 只有即時變聲的版本：這兩個鍵沒有作用，不要佔著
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
        if not getattr(ctrl, "hotkeys_enabled", True) or ctrl.hotkeys_paused:   # 快捷鍵已停用，或介面上正在錄新的快捷鍵
            return
        try:
            fn(*a)
        except (ValueError, KeyError) as e:
            ctrl.log("error", str(e))
    return run


if __name__ == "__main__":
    main()
