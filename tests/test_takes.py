"""輸出方式「存成音檔」：語音克隆整段合成存檔（不串流、不播放）、即時變聲錄一段再整段轉換、網頁 API。"""
import sys
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "rvc_bridge")]

pytest.importorskip("torch")
pytest.importorskip("torchaudio")

import fake_rvc  # noqa: E402
import fake_tts_server  # noqa: E402
from test_modes import _close_rvc, make_ctrl, rvc_port, sine_frames, tts_url, voice_dir, wait_for  # noqa: E402,F401

from app.segmenter import Utterance  # noqa: E402
from app.sounds import read_wav  # noqa: E402


def _client(ctrl, tmp_path):
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app
    return TestClient(create_app(ctrl, EventHub(), data_dir=tmp_path / "data"))


def test_clone_file_output_saves_whole_take(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.set_mode("clone")
    assert ctrl.wait_idle() and ctrl.pipeline is not None
    with pytest.raises(ValueError, match="輸出方式"):
        ctrl.update_settings({"output": "bogus"})
    ctrl.update_settings({"output": "file"})
    assert ctrl.snapshot()["settings"]["output"] == "file"
    assert not ctrl.segmenter.force_ptt, "語音克隆照原本的啟動模式"

    n0 = len(player.chunks)
    ctrl.say("把這句存起來")
    assert wait_for(lambda: len(ctrl.takes.items) == 1)
    req = fake_tts_server.Handler.requests[-1]
    assert req["text"] == "把这句存起来" and req["streaming_mode"] == 0 and "min_chunk_length" not in req, \
        "存成音檔要整段合成（不串流）"
    time.sleep(0.2)
    assert len(player.chunks) == n0, "存成音檔不能送到 Discord"
    t = ctrl.takes.items[0]
    assert t["kind"] == "clone" and t["text"] == "把這句存起來" and t["name"] == "把這句存起來" and t["voice"] == "Alice"
    sr, x = read_wav(ctrl.takes.path(t["id"]))
    assert sr == fake_tts_server.SR and abs(len(x) - sr // 2) < 10 and abs(np.abs(x).max() - 0.5) < 0.01, \
        "照原本的音量存，不正規化"
    saved = [e for e in events if e.get("kind") == "saved"]
    assert saved and saved[-1]["take"] == t["id"] and saved[-1]["seconds"] == 0.5 and saved[-1]["seq"] is not None

    # 講話（Whisper 辨識）的也存
    ctrl._on_utterance(Utterance(audio=np.zeros(16000, np.float32), t_start=0, t_end=0))
    assert wait_for(lambda: len(ctrl.takes.items) == 2)
    assert ctrl.takes.items[1]["text"] == "你好"
    assert wait_for(lambda: not list((tmp_path / "takes").glob("_tmp-*"))), "暫存檔要清掉"

    # 改回即時播放：照常出聲
    ctrl.update_settings({"output": "live"})
    ctrl.say("現在播出來")
    assert wait_for(lambda: len(player.chunks) > n0)
    assert fake_tts_server.Handler.requests[-1]["streaming_mode"] == ctrl.cfg.tts.streaming_mode
    assert len(ctrl.takes.items) == 2


def test_rvc_file_output_records_then_converts(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="bob")
    ctrl.update_settings({"segmenter_mode": "vad"})     # 即時變聲的錄音不管這個，一律按著錄
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle() and ctrl.backends["rvc"] == "ready" and ctrl.status == "converting"
    ctrl.voices.current.rvc["pitch"] = 7
    ctrl.rvc.set_params(pitch=7)
    ctrl.update_settings({"output": "file"})
    assert ctrl.segmenter.force_ptt and ctrl.segmenter.mode == "ptt" and ctrl.segmenter.max_s >= 300
    assert ctrl.status == "idle"

    n0 = len(player.chunks)
    ctrl.ptt(True)
    assert wait_for(lambda: ctrl.status == "recording")
    for f in sine_frames(1.5):
        ctrl.feed(f)
    assert wait_for(lambda: ctrl.seg_frames.empty())
    time.sleep(0.1)
    ctrl.ptt(False)
    assert wait_for(lambda: ctrl.takes_pending == 1 or len(ctrl.takes.items) == 1)
    assert wait_for(lambda: len(ctrl.takes.items) == 1, 20) and ctrl.wait_idle(20)
    assert ctrl.takes_pending == 0 and ctrl.status == "idle"
    assert len(player.chunks) == n0, "錄音的時候不能即時變聲送出去"
    t = ctrl.takes.items[0]
    assert t["kind"] == "rvc" and t["voice"] == "Bob" and t["pitch"] == 7 and t["name"].startswith("錄音")
    assert fake_rvc.Pipeline.last_args["pitch"] == 7, "用介面上調的音高"
    assert 1.3 < t["seconds"] < 1.9, t
    assert ctrl.takes.src_path(t["id"]) is not None, "原始錄音要留著（加進音效板後可以調整音高）"
    assert not list((tmp_path / "takes").glob("_tmp-*"))

    # 網頁 API：下載、加入音效板、刪除、復原
    client = _client(ctrl, tmp_path)
    st = client.get("/api/state").json()
    assert st["takes"][0]["id"] == t["id"] and st["takes_pending"] == 0 and "src" not in st["takes"][0]
    r = client.get(f"/api/takes/{t['id']}/file")
    assert r.status_code == 200 and r.content[:4] == b"RIFF" and "attachment" not in r.headers.get("content-disposition", "")
    r = client.get(f"/api/takes/{t['id']}/file?download=true")
    assert "attachment" in r.headers["content-disposition"] and ".wav" in r.headers["content-disposition"]
    assert "%3A" not in r.headers["content-disposition"] and ":" not in t["name"]
    assert client.get("/api/takes/nope/file").status_code == 404

    r = client.post(f"/api/takes/{t['id']}/to-sound")
    assert r.json()["ok"] and r.json()["name"] == t["name"]
    snd = ctrl.sounds.summary()[0]
    assert snd["voice_key"] == "bob" and snd["pitch"] == 7 and snd["repitch"] and snd["kind"] == "rvc"
    assert ctrl.takes.src_path(t["id"]) is not None, "加進音效板是複製，音檔這邊還在"

    assert client.post(f"/api/takes/{t['id']}/delete").json()["ok"]
    assert ctrl.snapshot()["takes"] == []
    assert client.post(f"/api/takes/{t['id']}/restore").json()["ok"]
    assert [d["id"] for d in ctrl.snapshot()["takes"]] == [t["id"]]
    assert client.post("/api/takes/nope/delete").status_code == 404

    # 改回即時播放：變聲恢復
    ctrl.update_settings({"output": "live"})
    assert ctrl.status == "converting" and not ctrl.segmenter.force_ptt
    assert ctrl.wait_idle()
    for f in sine_frames(1.0):
        ctrl.feed(f)
    assert wait_for(lambda: len(player.chunks) > n0), "改回即時播放後要照常變聲"


def test_rvc_file_output_needs_rvc_voice(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="bob")
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle()
    ctrl.update_settings({"output": "file"})
    ctrl.voices.voices["bob"].rvc_pth = None    # 模型不見了
    ctrl._on_utterance(Utterance(audio=np.zeros(16000, np.float32), t_start=0, t_end=0))
    assert any("沒有即時變聲模型" in e.get("text", "") for e in events if e.get("kind") == "error")
    assert ctrl.takes_pending == 0 and ctrl.takes.items == []


def test_rvc_file_output_silent_recording_blames_mic(voice_dir, tmp_path, tts_url, rvc_port):
    """麥克風靜音時錄到的是一片接近 0 的聲音：直接說是麥克風的問題，不送去轉換。"""
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="bob")
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle()
    ctrl.update_settings({"output": "file"})
    quiet = np.full(16000 * 4, 1.4e-5, np.float32)      # 實測：耳機按了靜音
    ctrl._on_utterance(Utterance(audio=quiet, t_start=0, t_end=0))
    errs = [e["text"] for e in events if e.get("kind") == "error"]
    assert any("靜音" in t and "麥克風" in t for t in errs), errs
    assert ctrl.takes_pending == 0 and ctrl.takes.items == []


def test_takebank_keeps_volume_and_cleans_tmp(tmp_path):
    from app.sounds import SoundBank, write_wav
    bank = SoundBank(tmp_path / "t", index="takes.json", normalize=False)
    src = tmp_path / "a.wav"
    write_wav(src, 32000, np.full(3200, 0.02, np.float32))
    d = bank.add(src, "小聲", "Bob", kind="clone", text="小聲")
    assert abs(read_wav(bank.path(d["id"]))[1].max() - 0.02) < 1e-3
    bank.tmp_path().write_bytes(b"x")
    again = SoundBank(tmp_path / "t", index="takes.json", normalize=False)
    assert [x["text"] for x in again.summary()] == ["小聲"] and not list((tmp_path / "t").glob("_tmp-*"))
    assert not (tmp_path / "t" / "sounds.json").exists()
