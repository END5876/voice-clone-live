"""VB-Cable：有沒有裝、輸出選對沒、「測試」按鈕。不需要真的音效卡。"""
import sys
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from app.audio_io import (cable_capture_for, cable_setup_path, discord_input_label,  # noqa: E402
                          has_vb_cable, tone_snr)
from app.config import Config  # noqa: E402
from test_core import FakePlayer, FakeSTT  # noqa: E402

APIS = [{"name": "MME"}, {"name": "Windows WASAPI"}]


def dev(name, out, api=0):
    return {"name": name, "max_input_channels": 0 if out else 2, "max_output_channels": 2 if out else 0, "hostapi": api}


def test_has_vb_cable():
    assert has_vb_cable([dev("喇叭 (Realtek)", True), dev("CABLE Input (VB-Audio Virtual Cable)", True)])
    assert not has_vb_cable([dev("喇叭 (Realtek)", True), dev("麥克風 (Realtek)", False)])


def test_capture_side_matches_same_driver():
    devices = [
        dev("CABLE Output (VB-Audio Virtual Cable)", False),
        dev("剞攜闔親瑞 (VB-Audio Cable A)", False),          # A/B 版：名稱前半段亂碼
        dev("剞攜闔親瑞 (VB-Audio Cable A)", False, api=1),
        dev("剞攜闔親瑞 (VB-Audio Cable B)", False, api=1),
        dev("麥克風 (Realtek)", False, api=1),
    ]
    assert cable_capture_for("剞攜栨汒 (VB-Audio Cable A)", devices, APIS) == 2      # 同一條線、優先 WASAPI
    assert cable_capture_for("CABLE Input (VB-Audio Virtual Cable)", devices, APIS) == 0
    assert cable_capture_for("CABLE Input (VB-Audio Virtual Cable)", [dev("麥克風 (Realtek)", False)], APIS) is None


def test_discord_label():
    assert discord_input_label("CABLE Output (VB-Audio Virtual Cable)") == "CABLE Output"
    assert discord_input_label("剞攜闔親瑞 (VB-Audio Cable A)") == "CABLE-A Output"
    assert discord_input_label("CABLE-B Output (VB-Audio Cable B)") == "CABLE-B Output"


def test_tone_snr_detects_tone_only():
    sr = 48000
    rng = np.random.default_rng(0)
    t = np.arange(sr) / sr
    silence = rng.normal(0, 1e-4, sr).astype(np.float32)
    tone = (0.05 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32) + silence
    speech_like = rng.normal(0, 0.1, sr).astype(np.float32)
    assert tone_snr(tone, sr, 1000) > 30
    assert tone_snr(silence, sr, 1000) < 30
    assert tone_snr(speech_like, sr, 1000) < 30
    assert tone_snr(np.zeros(10, np.float32), sr, 1000) == 0.0


def test_bundled_installer_path():
    p = cable_setup_path()
    if (ROOT / "drivers").exists():
        assert p is not None and p.name == "VBCABLE_Setup_x64.exe"


class Main:
    def __init__(self, name):
        self.name = name


def make_ctrl(tmp_path, out_name):
    from app.controller import Controller
    from app.rvc_client import RVCClient
    from app.tts_client import TTSClient
    from app.voices import VoiceBank
    cfg = Config()
    cfg.pipeline.log_dir = str(tmp_path / "logs")
    (tmp_path / "voices").mkdir()
    player = FakePlayer()
    player.main = Main(out_name)
    events = []
    ctrl = Controller(cfg, VoiceBank(tmp_path / "voices", "alice", overrides_path=tmp_path / "ov.json"), player,
                      stt_factory=FakeSTT, tts=TTSClient(cfg.tts),
                      rvc_factory=lambda **kw: RVCClient(cfg.rvc, **kw), emit=events.append)
    return ctrl, events


def wait_for(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_snapshot_flags_wrong_output(tmp_path):
    ctrl, _ = make_ctrl(tmp_path, "喇叭 (Realtek)")
    try:
        c = ctrl.snapshot()["cable"]
        assert c["installed"] is None and c["output_is_cable"] is False and c["test"]["state"] == ""
        assert c["discord_label"] == ""
        ctrl.player.main = Main("CABLE Input (VB-Audio Virtual Cable)")
        ctrl.cable_installed = True
        c = ctrl.snapshot()["cable"]
        assert c["installed"] is True and c["output_is_cable"] is True
        assert c["discord_label"] == "CABLE Output"
        ctrl.player.main = Main("ÄÄÄ (VB-Audio Cable A)")     # A/B 版名稱前半段是亂碼
        assert ctrl.snapshot()["cable"]["discord_label"] == "CABLE-A Output"
    finally:
        ctrl.rvc.close()


@pytest.mark.parametrize("ok", [True, False])
def test_cable_test_button(tmp_path, ok):
    ctrl, events = make_ctrl(tmp_path, "CABLE Input (VB-Audio Virtual Cable)")
    calls = []

    def probe(player):
        calls.append(player)
        time.sleep(0.1)
        return ok, "通了" if ok else "VB-Cable 沒有收到測試音"

    ctrl.cable_probe = probe
    try:
        ctrl.test_cable()
        assert ctrl.snapshot()["cable"]["test"]["state"] == "running"
        ctrl.test_cable()                                   # 測試中再按：不會跑第二次
        assert wait_for(lambda: ctrl.cable_test["state"] != "running")
        assert len(calls) == 1 and calls[0] is ctrl.player
        assert ctrl.cable_test["state"] == ("ok" if ok else "fail")
        assert any(e.get("kind") == ("info" if ok else "error") and "輸出測試" in e.get("text", "") for e in events)
    finally:
        ctrl.rvc.close()


def test_cable_test_api(tmp_path):
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app
    ctrl, _ = make_ctrl(tmp_path, "CABLE Input (VB-Audio Virtual Cable)")
    ctrl.cable_probe = lambda player: (True, "通了")
    try:
        client = TestClient(create_app(ctrl, EventHub(), data_dir=tmp_path / "data"))
        assert client.post("/api/cable-test", headers={"Origin": "http://evil.example"}).status_code == 403
        assert client.post("/api/cable-test").json()["ok"] is True
        assert wait_for(lambda: ctrl.cable_test["state"] == "ok")
    finally:
        ctrl.rvc.close()
