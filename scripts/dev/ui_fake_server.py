"""介面測試用伺服器（開發用）：假 RVC、不出聲的播放器、假的 VB-Cable 測試、設定引導還沒做完。

    .venv\\Scripts\\python -X utf8 scripts\\dev\\ui_fake_server.py 8796       :: 只有即時變聲的版本
    .venv\\Scripts\\python -X utf8 scripts\\dev\\ui_fake_server.py 8796 full  :: 完整版（語音克隆連不上，只看介面）

再用 scripts\\dev\\ui_check_rvc_only.py 在無頭 Edge 上檢查。
聲音放在暫存資料夾：aya（只有變聲）、bob（兩種都有）、carol（只有克隆）。
"""
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "rvc_bridge")]

import uvicorn  # noqa: E402

import fake_rvc  # noqa: E402
import rvc_server  # noqa: E402
from app.config import Config  # noqa: E402
from app.controller import Controller  # noqa: E402
from app.rvc_client import RVCClient  # noqa: E402
from app.sounds import SoundBank  # noqa: E402
from app.voices import VoiceBank  # noqa: E402
from app.web import EventHub, create_app  # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8796
FULL = len(sys.argv) > 2 and sys.argv[2] == "full"


class SilentPlayer:
    """播放器替身：側音開關、裝置記得住，其他一律什麼都不做（不會出聲）。"""
    output_sr = 48000
    output_choice = "auto"
    auto_level = True                     # 「自動平衡音量」開關（snapshot 要送給網頁，不能被 __getattr__ 變成函式）

    def __init__(self):
        self.monitor, self.monitor_device, self.monitor_volume, self.main_volume = None, "default", 0.6, 1.0
        self.main = types.SimpleNamespace(name="CABLE Input (VB-Audio Virtual Cable)", sr=48000)

    def set_monitor(self, on):
        self.monitor = types.SimpleNamespace(name=self.monitor_device) if on else None

    def set_monitor_device(self, d):
        self.monitor_device = d
        if self.monitor:
            self.monitor.name = d

    # 音效板：不出聲，只照時間走，讓時間軸看得到進度
    _fx_t0 = _fx_len = 0.0

    def play_fx(self, sr, pcm, pos=0.0):
        self._fx_t0, self._fx_len = time.time() - pos, len(pcm) / sr

    def seek_fx(self, pos):
        on = self.fx_playing
        if on:
            self._fx_t0 = time.time() - pos
        return on

    def stop_fx(self):
        self._fx_len = 0.0

    @property
    def fx_pos(self):
        return time.time() - self._fx_t0

    @property
    def fx_playing(self):
        return self.fx_pos < self._fx_len

    def set_main_volume(self, v):
        self.main_volume = v

    def set_monitor_volume(self, v):
        self.monitor_volume = v

    def __getattr__(self, name):          # push / clear / trim / play_fx…
        return lambda *a, **k: None


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# 伺服器通常是直接被關掉的，結束時清不到：啟動時清掉一天以前的（今天的可能是另一份正在跑的）
for old in Path(tempfile.gettempdir()).glob("vcl-ui-*"):
    if old.is_dir() and time.time() - old.stat().st_mtime > 86400:
        shutil.rmtree(old, ignore_errors=True)
tmp = Path(tempfile.mkdtemp(prefix="vcl-ui-"))
rport = free_port()
eng = rvc_server.Engine(str(tmp / "rvc"), rvc_module=fake_rvc.module, config=fake_rvc.config, offline=fake_rvc.offline)
threading.Thread(target=rvc_server.serve, args=(eng, "127.0.0.1", rport), daemon=True).start()
time.sleep(0.5)

for key, gsv, rvc in (("aya", False, True), ("bob", True, True), ("carol", True, False)):
    d = tmp / "voices" / key
    d.mkdir(parents=True)
    (d / "voice.yaml").write_text(f"name: {key.title()}\n", encoding="utf-8")
    if gsv:
        (d / "ref.wav").write_bytes(b"RIFF")
        (d / "ref.txt").write_text("測試", encoding="utf-8")
    if rvc:
        (d / "rvc").mkdir()
        (d / "rvc" / "m.pth").write_bytes(b"x")

cfg = Config()
cfg.rvc.port = rport
cfg.pipeline.log_dir = str(tmp / "logs")
cfg.tts.base_url = f"http://127.0.0.1:{free_port()}"      # 沒有人在聽：語音克隆會顯示連不上
hub = EventHub()
ctrl = Controller(cfg, VoiceBank(tmp / "voices", "aya", overrides_path=tmp / "ov.json"), SilentPlayer(),
                  stt_factory=object, tts=None, rvc_factory=lambda **kw: RVCClient(cfg.rvc, **kw),
                  emit=hub.publish, prefs_path=tmp / "prefs.json", sounds=SoundBank(tmp / "sounds"),
                  takes=SoundBank(tmp / "takes", index="takes.json", normalize=False), clone_available=FULL)
ctrl.cable_installed = True
ctrl.capture = types.SimpleNamespace(device=None, choice="", name="假的麥克風", _stream=object())
ctrl.passthrough_factory = lambda device, player: types.SimpleNamespace(close=lambda: None)   # 原始聲音：不開真的麥克風
ctrl.cable_probe = lambda player: (True, "VB-Cable 收到測試音")
ctrl.setup_done = False
ctrl.set_mode("rvc")
print(f"ready http://127.0.0.1:{PORT}（{'完整版' if FULL else '只有即時變聲'}，資料在 {tmp}）", flush=True)
uvicorn.run(create_app(ctrl, hub), host="127.0.0.1", port=PORT, log_level="warning")
