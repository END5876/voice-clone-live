"""插拔裝置：偵測到裝置名單變了 → 全部關掉、PortAudio 重新初始化、照使用者選的重新打開。
不開真的音訊裝置：Player / AudioCapture / PortAudio 都換成假的。"""
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "rvc_bridge")]

pytest.importorskip("torch")
pytest.importorskip("torchaudio")

import fake_rvc  # noqa: E402,F401
import fake_tts_server  # noqa: E402,F401
from test_modes import _close_rvc, make_ctrl, rvc_port, tts_url, voice_dir, wait_for  # noqa: E402,F401
from test_raw import FakePass  # noqa: E402

from app import audio_io  # noqa: E402


class Calls(list):
    pass


class HotCapture:
    def __init__(self, calls, note=""):
        self.calls, self.note = calls, note
        self.device, self.choice, self.name, self._stream = 3, "ACME 麥克風", "ACME 麥克風", object()

    def stop(self):
        self.calls.append("capture.stop")
        self._stream = None

    def reopen(self):
        self.calls.append("capture.reopen")
        self._stream = object()
        return self.note


@pytest.fixture
def hot(voice_dir, tmp_path, tts_url, rvc_port, monkeypatch):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    calls = Calls()
    player.close = lambda: calls.append("player.close")
    player.reopen_result = (False, [])

    def reopen():
        calls.append("player.reopen")
        return player.reopen_result
    player.reopen = reopen
    ctrl.capture = HotCapture(calls)
    ctrl.pa_reinit = lambda: calls.append("reinit")
    ctrl.passthrough_factory = FakePass
    FakePass.opened = []
    lists = [{"inputs": [{"name": "ACME 麥克風"}], "outputs": []},
             {"inputs": [{"name": "ACME 麥克風"}, {"name": "ACME USB 麥克風"}], "outputs": []}]
    monkeypatch.setattr(audio_io, "list_devices", lambda: lists.pop(0) if len(lists) > 1 else lists[0])
    monkeypatch.setattr(audio_io, "has_vb_cable", lambda: True)
    return ctrl, player, events, calls


def test_rescan_closes_everything_before_reinit(hot):
    ctrl, player, events, calls = hot
    ctrl.set_raw(True)
    rev = ctrl.snapshot()["devices_rev"]
    assert ctrl.rescan_devices()
    # 所有串流都關掉才重新初始化，之後再打開
    assert calls == ["capture.stop", "player.close", "reinit", "player.reopen", "capture.reopen"]
    assert FakePass.opened[0].closed and len(FakePass.opened) == 2 and ctrl.raw   # 原始聲音照樣開著
    assert ctrl.snapshot()["devices_rev"] == rev + 1                             # 前端看到就重新抓清單
    texts = [e["text"] for e in events if e.get("type") == "log"]
    assert any("插上了 ACME USB 麥克風" in t for t in texts)


def test_rescan_reports_fallback_and_waits_for_busy(hot):
    ctrl, player, events, calls = hot
    ctrl.capture.note = "找不到麥克風「ACME 麥克風」，先用系統預設（X）；插回來會自動換回去"
    player.reopen_result = (False, ["側音裝置打不開，先關掉側音（壞了）"])
    ctrl.cable_test = {"state": "running", "text": ""}
    assert not ctrl.rescan_devices() and not calls        # 「測試」進行中：下次再試
    ctrl.cable_test = {"state": "", "text": ""}
    assert ctrl.rescan_devices()
    errs = [e["text"] for e in events if e.get("type") == "log" and e.get("kind") == "error"]
    assert any("先用系統預設" in t for t in errs) and any("側音" in t for t in errs)


def test_rescan_reloads_rvc_when_output_rate_changes(hot):
    ctrl, player, events, calls = hot
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle() and ctrl.rvc.ready
    player.reopen_result = (True, [])
    assert ctrl.rescan_devices()
    assert ctrl.wait_idle() and ctrl.rvc.loaded_key == ctrl.voices.current_key   # 照新的取樣率重新載入
    assert any(e.get("status") == "loading" for e in events)


def test_device_watch_waits_until_list_settles(hot):
    ctrl, *_ = hot
    seen = []
    ctrl.rescan_devices = lambda: seen.append(1) or True
    sigs = [("a",), ("a",), ("b",), ("c",)]
    ctrl.start_device_watch(interval=0.01, signature=lambda: sigs.pop(0) if len(sigs) > 1 else sigs[0])
    time.sleep(0.3)
    assert seen == [1]          # b 只出現一次（還在列舉）不算；c 連續兩次才重新打開，之後不再重複


def test_device_signature_is_hashable_on_windows():
    sig = audio_io.device_signature()
    if sys.platform != "win32":
        assert sig is None
    else:
        assert len(sig) == 2 and hash(sig) is not None
