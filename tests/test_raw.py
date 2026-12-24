"""原始聲音：不變聲，另一路麥克風直接送到輸出。開關、跟模式／聲音／存成音檔的互動、換裝置重開、快捷鍵、網頁 API、
重新取樣接縫連續。"""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "rvc_bridge")]

pytest.importorskip("torch")
pytest.importorskip("torchaudio")

import fake_rvc  # noqa: E402,F401
import fake_tts_server  # noqa: E402,F401
from test_modes import _close_rvc, make_ctrl, rvc_port, sine_frames, tts_url, voice_dir, wait_for  # noqa: E402,F401

from app.player import LinearResampler  # noqa: E402


class FakePass:
    """代替 audio_io.Passthrough：記下開了幾路、開在哪個麥克風。"""
    opened: list = []

    def __init__(self, device, player):
        self.device, self.player, self.closed = device, player, False
        FakePass.opened.append(self)

    def close(self):
        self.closed = True


class FakeCapture:
    device = 3
    choice = "我的麥克風"
    name = "我的麥克風"
    _stream = object()

    def set_device(self, choice):
        self.device, self.choice = 5, choice


def _ctrl(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.capture = FakeCapture()
    ctrl.passthrough_factory = FakePass
    FakePass.opened = []
    return ctrl, player, events


def test_raw_bypasses_voice_changer(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = _ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle() and ctrl.rvc.ready
    ctrl.set_raw(True)
    assert ctrl.raw and ctrl.snapshot()["raw"] is True
    assert len(FakePass.opened) == 1 and FakePass.opened[0].device == 3
    sent = []
    ctrl.rvc.feed = sent.append
    for f in sine_frames(0.5):
        ctrl.feed(f)
    assert not sent                       # 麥克風不送 RVC
    assert ctrl.level > 0                 # 音量表照樣動
    ctrl.set_raw(True)                    # 已經開著：不會多開一路
    assert len(FakePass.opened) == 1

    # 選任何一個聲音就關掉原始聲音
    ctrl.select_voice(ctrl.voices.current_key)
    assert not ctrl.raw and FakePass.opened[0].closed
    for f in sine_frames(0.2):
        ctrl.feed(f)
    assert sent


def test_raw_in_clone_mode_skips_pipeline(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, _, _ = _ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.set_mode("clone")
    assert ctrl.wait_idle()
    ctrl.toggle_raw()
    assert ctrl.raw
    while not ctrl.seg_frames.empty():
        ctrl.seg_frames.get_nowait()
    for f in sine_frames(0.3):
        ctrl.feed(f)
    assert ctrl.seg_frames.empty()        # 不送進斷句器
    ctrl.toggle_raw()
    assert not ctrl.raw and FakePass.opened[0].closed
    # 換模式不影響原始聲音
    ctrl.set_raw(True)
    ctrl.set_mode("rvc")
    assert ctrl.raw


def test_raw_and_file_output_exclude_each_other(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, _, _ = _ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle()
    ctrl.update_settings({"output": "file"})
    ctrl.set_raw(True)
    assert ctrl.output == "live" and not ctrl.segmenter.force_ptt
    ctrl.update_settings({"output": "file"})
    assert not ctrl.raw and ctrl.output == "file"


def test_raw_errors_and_device_change(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, _, events = _ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.capture = None
    with pytest.raises(ValueError, match="找不到麥克風"):
        ctrl.set_raw(True)
    assert not ctrl.raw

    def broken(device, player):
        raise RuntimeError("Invalid device")
    ctrl.capture = FakeCapture()
    ctrl.passthrough_factory = broken
    with pytest.raises(ValueError, match="打不開麥克風"):
        ctrl.set_raw(True)
    assert not ctrl.raw

    # 開著時換麥克風：原始聲音那一路跟著換過去
    ctrl.passthrough_factory = FakePass
    ctrl.set_raw(True)
    ctrl.update_settings({"input_device": "別的麥克風"})
    assert ctrl.raw and FakePass.opened[0].closed and FakePass.opened[-1].device == 5
    # 換過去打不開：關掉原始聲音並說明
    ctrl.passthrough_factory = broken
    ctrl.update_settings({"input_device": "壞掉的麥克風"})
    assert not ctrl.raw
    assert any("原始聲音關掉了" in e.get("text", "") for e in events)


def test_start_raw_on_launch(voice_dir, tmp_path, tts_url, rvc_port):
    """程式剛打開先是原始聲音，引擎照樣在背景載入；選聲音才變聲。"""
    ctrl, _, _ = _ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.start_raw()
    ctrl.set_mode("rvc")
    ctrl.load_prefs()
    assert ctrl.wait_idle() and ctrl.rvc.ready
    assert ctrl.raw and len(FakePass.opened) == 1
    ctrl.select_voice(ctrl.voices.current_key)
    assert not ctrl.raw and FakePass.opened[0].closed


def test_start_raw_without_microphone(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, _, events = _ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.capture._stream = None                  # 沒插麥克風：維持原始聲音，換到有的麥克風就接上
    ctrl.start_raw()
    assert ctrl.raw and not FakePass.opened
    ctrl.capture._stream = object()
    ctrl.update_settings({"input_device": "別的麥克風"})
    assert ctrl.raw and FakePass.opened[-1].device == 5

    ctrl.set_raw(False)

    def broken(device, player):
        raise RuntimeError("Invalid device")
    ctrl.passthrough_factory = broken            # 有麥克風但打不開：退回變聲並說明
    ctrl.start_raw()
    assert not ctrl.raw
    assert any("沒辦法用原始聲音" in e.get("text", "") for e in events)


def test_raw_api_and_hotkey(voice_dir, tmp_path, tts_url, rvc_port):
    import main
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app

    ctrl, _, _ = _ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    c = TestClient(create_app(ctrl, EventHub(), data_dir=tmp_path / "data"))
    assert c.post("/api/raw", json={"on": True}).json()["ok"] and ctrl.raw
    assert c.post("/api/raw", json={"on": False}).json()["ok"] and not ctrl.raw

    class FakeKB:
        def __init__(self):
            self.keys = {}

        def add_hotkey(self, key, fn, args=()):
            self.keys[key] = (fn, args)
            return key

        def remove_hotkey(self, h):
            pass

    assert ctrl.global_hotkeys()["toggle_raw"] == "ctrl+f12"
    hk = main.Hotkeys(ctrl, ctrl.cfg.hotkeys)
    hk.kb = FakeKB()
    hk.register_all()
    fn, args = hk.kb.keys["ctrl+f12"]
    fn(*args)
    assert ctrl.raw
    ctrl.set_hotkey("global:toggle_raw", "ctrl+f11")
    assert ctrl.cfg.hotkeys.toggle_raw == "ctrl+f11"


def test_linear_resampler_is_continuous_across_blocks():
    sr_in, sr_out, f = 44100, 48000, 440
    x = np.sin(2 * np.pi * f * np.arange(sr_in) / sr_in).astype(np.float32)
    r = LinearResampler(sr_in, sr_out)
    y = np.concatenate([r(x[i:i + 441]) for i in range(0, len(x), 441)])
    assert abs(len(y) - sr_out) <= 2
    ref = np.sin(2 * np.pi * f * (np.arange(len(y)) * sr_in / sr_out - 1) / sr_in)   # 晚一個輸入取樣
    assert np.max(np.abs(y[10:] - ref[10:])) < 0.01                                   # 沒有接縫的跳動
    same = LinearResampler(48000, 48000)
    assert same(x[:100]) is x[:100] or np.array_equal(same(x[:100]), x[:100])


def test_com_usable_from_any_thread():
    """網頁請求、快捷鍵的執行緒沒有自己初始化 COM，也要能開 WASAPI 串流（不然「打不開麥克風 … WDM-KS error 0」）。"""
    import sys

    import pytest
    if sys.platform != "win32":
        pytest.skip("只有 Windows")
    import ctypes
    import threading

    import app.audio_io  # noqa: F401 — 匯入時就打開
    out = []

    def check():
        kind, qualifier = ctypes.c_int(-1), ctypes.c_int(-1)
        out.append(ctypes.windll.ole32.CoGetApartmentType(ctypes.byref(kind), ctypes.byref(qualifier)))

    t = threading.Thread(target=check)
    t.start()
    t.join()
    assert out == [0]       # 沒打開時是 CO_E_NOTINITIALIZED
