"""第一次使用的設定引導：完成狀態的記憶、「試一句」播到選的裝置、網頁 API、已經開著時不開第二份。"""
import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from test_modes import make_ctrl, rvc_port, tts_url, voice_dir, wait_for, _close_rvc  # noqa: E402,F401


class FakeOut:
    """假的「試一句」播放裝置。"""
    made = []

    def __init__(self, device):
        if device == "壞掉的裝置":
            raise RuntimeError("PortAudio error -9996")
        self.device, self.chunks, self.closed = device, [], 0
        FakeOut.made.append(self)

    def push(self, sr, pcm):
        self.chunks.append((sr, pcm))

    def clear(self):
        pass

    is_playing = False

    def close(self):
        self.closed += 1


def test_setup_done_is_remembered(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.prefs_path = tmp_path / "prefs.json"
    assert ctrl.snapshot()["setup_done"] is False                 # 全新的電腦：要跑設定引導
    ctrl.set_setup_done(True)
    assert json.loads(ctrl.prefs_path.read_text(encoding="utf-8"))["setup_done"] is True
    ctrl.update_settings({"monitor_volume": 0.3})                  # 存其他設定不能把它洗掉
    assert json.loads(ctrl.prefs_path.read_text(encoding="utf-8"))["setup_done"] is True

    ctrl2, *_ = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl2.prefs_path = ctrl.prefs_path
    ctrl2.load_prefs()
    assert ctrl2.snapshot()["setup_done"] is True
    ctrl2.set_setup_done(False)                                    # 「重新跑一次設定引導」
    assert json.loads(ctrl.prefs_path.read_text(encoding="utf-8"))["setup_done"] is False


def test_preview_plays_to_chosen_device_only(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.preview_factory = FakeOut
    FakeOut.made.clear()
    with pytest.raises(ValueError, match="還在載入"):
        ctrl.preview("哈囉", "耳機")

    ctrl.set_mode("clone")
    assert ctrl.wait_idle()
    n_main = len(player.chunks)
    with pytest.raises(ValueError, match="請輸入"):
        ctrl.preview("  ", "耳機")
    ctrl.preview("哈囉，聽得到嗎？", "耳機")
    assert wait_for(lambda: any(e.get("type") == "preview" for e in events))
    ev = next(e for e in events if e.get("type") == "preview")
    assert ev["state"] == "done"
    out = FakeOut.made[-1]
    assert out.device == "耳機" and sum(len(p) for _, p in out.chunks) > 0 and out.closed
    assert len(player.chunks) == n_main                           # 不能送到 Discord
    assert ctrl._preview_out is None

    with pytest.raises(ValueError, match="打不開這個播放裝置"):
        ctrl.preview("哈囉", "壞掉的裝置")


def test_preview_reports_tts_failure(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.preview_factory = FakeOut
    ctrl.set_mode("clone")
    assert ctrl.wait_idle()

    def boom(text, cancel=None):
        raise RuntimeError("GPT-SoVITS 回傳 500")
        yield  # noqa: unreachable — 讓它是產生器

    ctrl.tts.stream = boom
    ctrl.preview("哈囉", "default")
    assert wait_for(lambda: any(e.get("type") == "preview" for e in events))
    ev = next(e for e in events if e.get("type") == "preview")
    assert ev["state"] == "fail" and "500" in ev["text"]


def test_setup_web_api(voice_dir, tmp_path, tts_url, rvc_port, monkeypatch):
    from fastapi.testclient import TestClient

    from app import winutil
    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.prefs_path = tmp_path / "prefs.json"
    ctrl.preview_factory = FakeOut
    client = TestClient(create_app(ctrl, EventHub(), data_dir=tmp_path / "data"))

    assert client.post("/api/setup", json={"done": True}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post("/api/setup", json={"done": True}).json()["ok"] and ctrl.setup_done is True
    assert client.get("/api/state").json()["setup_done"] is True

    r = client.post("/api/preview", json={"text": "哈囉"})
    assert r.status_code == 400 and "還在載入" in r.json()["error"]
    client.post("/api/mode", json={"mode": "clone"})
    assert ctrl.wait_idle()
    assert client.post("/api/preview", json={"text": "哈囉", "device": "耳機"}).json()["ok"]
    assert wait_for(lambda: any(e.get("type") == "preview" for e in events))

    made = []
    monkeypatch.setattr(winutil, "create_desktop_shortcut", lambda root: made.append(root) or "C:\\桌面\\voice-clone-live.lnk")
    r = client.post("/api/shortcut").json()
    assert r["ok"] and r["path"].endswith(".lnk") and made == [ROOT]

    def fail(root):
        raise ValueError("沒辦法建立桌面捷徑（存取被拒）")
    monkeypatch.setattr(winutil, "create_desktop_shortcut", fail)
    r = client.post("/api/shortcut")
    assert r.status_code == 400 and "捷徑" in r.json()["error"]


def test_clear_convert_on_startup(tmp_path):
    import main
    work = tmp_path / "convert"
    work.mkdir()
    (work / "input.webm").write_bytes(b"x" * 100)
    (work / "pre.wav").write_bytes(b"x")
    main._clear_convert(work)
    assert not work.exists()
    main._clear_convert(work)                    # 沒有這個資料夾也不會出錯


def test_already_running_detection(voice_dir, tmp_path, tts_url, rvc_port):
    import threading

    import uvicorn

    import main
    from app.web import EventHub, create_app
    from test_modes import free_port

    port = free_port()
    assert main._already_running(f"http://127.0.0.1:{port}") is False     # 沒人在聽

    ctrl, *_ = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    server = uvicorn.Server(uvicorn.Config(create_app(ctrl, EventHub()), host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    try:
        assert wait_for(lambda: server.started)
        assert main._already_running(f"http://127.0.0.1:{port}") is True
        assert main._already_running(tts_url) is False                     # 別的程式佔用不算
    finally:
        server.should_exit = True
        t.join(5)


def test_one_off_refuses_vb_cable(monkeypatch):
    from app import player as player_mod

    class FakeSink:
        def __init__(self, device):
            self.name, self.sr, self.closed = device, 48000, False

        def close(self):
            self.closed = True

        def start(self):
            pass

        pending_samples = 0

    monkeypatch.setattr(player_mod, "_Sink", FakeSink)
    with pytest.raises(ValueError, match="VB-Cable"):
        player_mod.OneOff("CABLE Input (VB-Audio Virtual Cable)")
    out = player_mod.OneOff("耳機 (HyperX Cloud II)")
    out.sink.push = lambda pcm: setattr(out, "got", len(pcm))
    out.push(32000, np.zeros(32000, np.float32))
    assert out.got == 48000                                                   # 32 kHz → 裝置的 48 kHz
    assert out.is_playing is False
