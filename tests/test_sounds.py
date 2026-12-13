"""音效板：存檔與音量正規化、播放器混音（不被講話的聲音排在後面或切掉）、控制中心與網頁 API。"""
import collections
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from app.sounds import PEAK_MAX, SoundBank, read_wav, write_wav  # noqa: E402


def _wav(path, seconds=1.0, amp=0.9, sr=40000):
    t = np.arange(int(seconds * sr)) / sr
    write_wav(path, sr, (amp * np.sin(2 * np.pi * 300 * t)).astype(np.float32))
    return path


# ---------------- 存檔 ----------------
def test_soundbank_add_rename_delete_restore(tmp_path):
    bank = SoundBank(tmp_path / "sounds")
    loud = bank.add(_wav(tmp_path / "a.wav", 1.0, amp=0.99), "  笑聲  ", "Alice")
    quiet = bank.add(_wav(tmp_path / "b.wav", 2.0, amp=0.02), "嗨", "Bob")
    assert loud["name"] == "笑聲" and loud["seconds"] == 1.0 and quiet["seconds"] == 2.0
    # 音量拉到差不多：大聲的壓下來、小聲的拉上來，都不超過 PEAK_MAX
    for d in (loud, quiet):
        sr, x = bank.load(d["id"])
        rms = float(np.sqrt(np.mean(x * x)))
        assert sr == 40000 and np.abs(x).max() <= PEAK_MAX + 1e-3 and 0.05 < rms < 0.12, (d["name"], rms)

    with pytest.raises(ValueError):
        bank.rename(loud["id"], "   ")
    bank.rename(loud["id"], "大笑")
    bank.remove(loud["id"])
    assert [d["name"] for d in bank.summary()] == ["嗨"]
    with pytest.raises(KeyError):
        bank.load(loud["id"])
    bank.restore(loud["id"])
    assert [d["name"] for d in bank.summary()] == ["大笑", "嗨"], "復原要放回原本的位置"
    with pytest.raises(KeyError):
        bank.restore(loud["id"])

    # 重開程式：清單還在；刪掉沒復原的不能再復原、檔案清掉
    bank.remove(quiet["id"])
    again = SoundBank(tmp_path / "sounds")
    assert [d["name"] for d in again.summary()] == ["大笑"]
    assert not list((tmp_path / "sounds").glob("*.del"))
    # 檔案被手動刪掉的就不列出來
    (tmp_path / "sounds" / f"{loud['id']}.wav").unlink()
    assert SoundBank(tmp_path / "sounds").summary() == []


def test_soundbank_survives_broken_index(tmp_path):
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "sounds.json").write_text("{壞掉", encoding="utf-8")
    assert SoundBank(tmp_path / "s").summary() == []


# ---------------- 播放器混音 ----------------
def _sink():
    from app.player import _Sink
    s = _Sink.__new__(_Sink)
    s._buf, s._lock, s.volume, s.sr = collections.deque(), threading.Lock(), 1.0, 48000
    return s


def test_sink_mixes_fx_with_voice():
    s = _sink()
    s.push(np.full(6, 0.2, np.float32))          # 講話
    s.play_fx(np.full(4, 0.3, np.float32))       # 音效
    out = np.zeros((6, 1), np.float32)
    s._callback(out, 6, None, None)
    assert np.allclose(out[:, 0], [0.5, 0.5, 0.5, 0.5, 0.2, 0.2]), "音效要疊在講話上，不是排在後面"
    assert s.fx_pending == 0 and s.pending_samples == 0
    # 新的音效取代舊的；stop_fx 馬上停
    s.play_fx(np.full(10, 0.3, np.float32))
    s.play_fx(np.full(10, 0.1, np.float32))
    s._callback(out, 6, None, None)
    assert np.allclose(out[:, 0], 0.1)
    s.stop_fx()
    s._callback(out, 6, None, None)
    assert np.allclose(out[:, 0], 0) and s.fx_pending == 0
    # 疊起來太大聲：平滑壓下來，不會硬截斷
    s.push(np.full(4, 0.8, np.float32))
    s.play_fx(np.full(4, 0.8, np.float32))
    out4 = np.zeros((4, 1), np.float32)
    s._callback(out4, 4, None, None)
    assert 0.7 < out4[0, 0] < 0.96


def test_trim_does_not_cut_fx():
    """即時變聲每塊都會 trim(0.6)；音效走另一條緩衝，不能被切掉。"""
    s = _sink()
    s.play_fx(np.full(48000 * 3, 0.1, np.float32))
    s.push(np.zeros(48000, np.float32))
    s.trim(int(0.6 * 48000))
    assert s.fx_pending == 48000 * 3
    s.clear()                                    # 切換模式清掉講話的聲音，音效照播
    assert s.fx_pending == 48000 * 3


def test_volume_applies_immediately():
    """正在播的音效、已經在緩衝裡的講話聲，調音量馬上生效，而且是滑順地過去。"""
    s = _sink()
    out = np.zeros((100, 1), np.float32)
    s.play_fx(np.full(400, 0.2, np.float32))
    s.push(np.full(400, 0.1, np.float32))
    s._callback(out, 100, None, None)
    assert np.allclose(out, 0.3)
    s.volume = 2.0
    s._callback(out, 100, None, None)
    assert abs(out[0, 0] - 0.3) < 1e-4 and abs(out[-1, 0] - 0.6) < 1e-4
    assert np.abs(np.diff(out[:, 0])).max() < 0.01, "不能突然跳，會喀一聲"
    s._callback(out, 100, None, None)
    assert np.allclose(out, 0.6)
    s.volume = 0.0
    s._callback(out, 100, None, None)
    assert abs(out[-1, 0]) < 1e-6


def test_sink_seek_fx():
    s = _sink()
    s.sr = 10
    assert s.seek_fx(1) is False, "沒有在播"
    s.play_fx(np.arange(20, dtype=np.float32) / 100, 1.0)
    out = np.zeros((2, 1), np.float32)
    s._callback(out, 2, None, None)
    assert np.allclose(out[:, 0], [0.10, 0.11]) and s.fx_pos == 1.2
    assert s.seek_fx(0.5)
    s._callback(out, 2, None, None)
    assert np.allclose(out[:, 0], [0.05, 0.06])
    assert s.seek_fx(99)                         # 超過結尾：就播完
    s._callback(out, 2, None, None)
    assert np.allclose(out, 0) and s.fx_pending == 0 and s.fx_pos == 0


def test_null_sink_has_fx():
    from app.player import _NullSink
    n = _NullSink()
    n.play_fx(np.zeros(10, np.float32))
    n.stop_fx()
    assert n.fx_pending == 0


# ---------------- 控制中心＋網頁 API ----------------
def test_soundboard_api(tmp_path):
    from fastapi.testclient import TestClient

    from app.config import Config
    from app.controller import Controller
    from app.web import EventHub, create_app
    from app.voices import VoiceBank
    from test_modes import FakePlayer

    (tmp_path / "voices").mkdir()
    player = FakePlayer()
    sounds = SoundBank(tmp_path / "sounds")
    ctrl = Controller(Config(), VoiceBank(tmp_path / "voices"), player, stt_factory=object, tts=None,
                      rvc_factory=lambda **kw: type("R", (), {"info": {}, "close": lambda self: None})(),
                      sounds=sounds)
    client = TestClient(create_app(ctrl, EventHub(), data_dir=tmp_path / "data"))
    a = sounds.add(_wav(tmp_path / "a.wav", 0.5), "笑聲", "Alice")
    b = sounds.add(_wav(tmp_path / "b.wav", 0.5), "尖叫", "Bob")

    assert client.post(f"/api/sounds/{a['id']}/play").json()["ok"]
    assert player.fx[0] == 40000 and len(player.fx[1]) == 20000
    assert client.get("/api/state").json()["fx_playing"] == a["id"]
    # 按另一顆：換成那個；再按一次同一顆：停
    client.post(f"/api/sounds/{b['id']}/play")
    assert ctrl.fx_playing == b["id"] and player.fx is not None
    client.post(f"/api/sounds/{b['id']}/play")
    assert ctrl.fx_playing is None and player.fx is None
    # 播完自動恢復成沒在播
    client.post(f"/api/sounds/{a['id']}/play")
    player.fx = None
    end = time.time() + 3
    while ctrl.fx_playing and time.time() < end:
        time.sleep(0.02)
    assert ctrl.fx_playing is None
    # Esc（停止播放）也停音效
    client.post(f"/api/sounds/{a['id']}/play")
    client.post("/api/cancel")
    assert ctrl.fx_playing is None and player.fx is None

    # 時間軸：沒在播就從那裡開始；正在播就跳過去（不會像按按鈕那樣停掉）；別的音效就換過去
    seek = lambda sid, pos: client.post(f"/api/sounds/{sid}/seek", json={"pos": pos})  # noqa: E731
    assert seek(a["id"], 0.2).json()["ok"] and player.fx_pos == 0.2 and ctrl.fx_playing == a["id"]
    old = player.fx
    assert seek(a["id"], 0.3).json()["ok"] and player.fx is old
    st = client.get("/api/state").json()
    assert st["fx_playing"] == a["id"] and st["fx_pos"] == 0.3
    assert seek(b["id"], 0.1).json()["ok"] and player.fx is not old and ctrl.fx_playing == b["id"]
    for bad in (None, -1, "abc", "nan"):
        assert seek(a["id"], bad).status_code == 400
    assert seek("nope", 0).status_code == 404
    client.post("/api/sounds/stop")
    assert ctrl.fx_playing is None and client.get("/api/state").json()["fx_pos"] == 0

    assert client.post(f"/api/sounds/{a['id']}/rename", json={"name": "大笑"}).json()["ok"]
    assert client.post(f"/api/sounds/{a['id']}/rename", json={"name": " "}).status_code == 400
    assert client.post("/api/sounds/nope/play").status_code == 404
    # 刪掉正在播的：先停；可以復原
    client.post(f"/api/sounds/{a['id']}/play")
    r = client.post(f"/api/sounds/{a['id']}/delete").json()
    assert r["ok"] and r["name"] == "大笑" and ctrl.fx_playing is None
    assert [d["name"] for d in client.get("/api/state").json()["sounds"]] == ["尖叫"]
    assert client.post(f"/api/sounds/{a['id']}/restore").json()["ok"]
    assert [d["name"] for d in client.get("/api/state").json()["sounds"]] == ["大笑", "尖叫"]
    sr, x = read_wav(sounds.path(a["id"]))
    assert sr == 40000


def test_soundbank_keeps_source_for_repitch(tmp_path):
    bank = SoundBank(tmp_path / "sounds")
    src = _wav(tmp_path / "上傳.mp3", 0.5)
    d = bank.add(_wav(tmp_path / "out.wav", 0.5), "嗨", "Alice", voice_key="alice", pitch=12, src=src)
    assert not src.exists() and bank.src_path(d["id"]).name == f"{d['id']}.src.mp3"
    assert bank.summary()[0]["repitch"] and bank.summary()[0]["pitch"] == 12
    bank.replace_audio(d["id"], _wav(tmp_path / "o2.wav", 2.0), -3)
    assert bank.get(d["id"])["pitch"] == -3 and bank.get(d["id"])["seconds"] == 2.0
    assert len(bank.load(d["id"])[1]) == 80000, "快取要換成新的"
    # 刪除／復原連原始音檔一起
    bank.remove(d["id"])
    assert not list((tmp_path / "sounds").glob("*.src.mp3"))
    bank.restore(d["id"])
    assert bank.src_path(d["id"]) is not None
    bank.remove(d["id"])
    SoundBank(tmp_path / "sounds")
    assert not list((tmp_path / "sounds").glob("*.del")), "下次啟動清掉"
    # 舊版建的（沒有 src）不能調
    old = bank.add(_wav(tmp_path / "o3.wav", 0.5), "舊的")
    assert bank.summary()[-1]["repitch"] is False and bank.src_path(old["id"]) is None


def test_soundbank_versions(tmp_path):
    """一個音效好幾個聲音版本：加、選、刪、復原；最上層的欄位永遠是現在選的那個；舊的音效當作一個版本。"""
    bank = SoundBank(tmp_path / "sounds")
    d = bank.add(_wav(tmp_path / "a.wav", 1.0), "嗨", "Alice", voice_key="alice", pitch=12,
                 src=_wav(tmp_path / "s.wav", 1.0))
    sid = d["id"]
    assert [v["vid"] for v in bank.summary()[0]["versions"]] == [""], "還沒加版本的當作一個（vid 空的）"
    assert "versions" not in bank.get(sid), "只有一個版本時不用改存檔格式"
    v = bank.add_version(sid, _wav(tmp_path / "b.wav", 2.0), "Bob", voice_key="bob", pitch=0, select=False)
    raw = bank.add_version(sid, _wav(tmp_path / "c.wav", 0.5), raw=True)
    d = bank.get(sid)
    assert d["cur"] == raw["vid"] and d.get("raw") and d["voice"] == "" and d["seconds"] == 0.5
    assert (tmp_path / "sounds" / f"{sid}-{v['vid']}.wav").is_file()
    assert len(bank.load(sid)[1]) == 20000, "播的是現在選的版本"
    bank.select_version(sid, v["vid"])
    assert bank.get(sid)["voice_key"] == "bob" and "raw" not in bank.get(sid) and len(bank.load(sid)[1]) == 80000
    with pytest.raises(KeyError):
        bank.select_version(sid, "nope")

    # 換掉某個版本（不是現在選的那個也行）
    bank.replace_audio(sid, _wav(tmp_path / "a2.wav", 1.5), 7, voice="Alice", voice_key="alice", vid="")
    assert bank.version(sid, "")["pitch"] == 7 and bank.version(sid, "")["seconds"] == 1.5
    assert bank.get(sid)["voice_key"] == "bob", "現在選的不變"

    # 刪除版本：刪現在選的就換到旁邊那個；可以復原；只剩一個不能刪
    bank.remove_version(sid, v["vid"])
    assert bank.get(sid)["cur"] == raw["vid"] and len(bank.versions(bank.get(sid))) == 2
    bank.restore_version(sid, v["vid"])
    assert [x["vid"] for x in bank.versions(bank.get(sid))] == ["", v["vid"], raw["vid"]]
    assert bank.get(sid)["cur"] == v["vid"]
    bank.remove_version(sid, raw["vid"])
    bank.remove_version(sid, "")
    with pytest.raises(ValueError):
        bank.remove_version(sid, v["vid"])

    # 聲音改名：每個版本記的聲音都跟著改
    bank.restore_version(sid, "")
    assert bank.rename_voice("alice", "alicia", "Alicia") == 1
    assert bank.version(sid, "")["voice_key"] == "alicia"

    # 重開：版本、現在選的都還在；整個刪掉、復原連每個版本的檔案
    again = SoundBank(tmp_path / "sounds")
    d = again.get(sid)
    assert d["cur"] == "" and [x["vid"] for x in again.versions(d)] == ["", v["vid"]]
    assert not list((tmp_path / "sounds").glob("*.del")), "沒復原的版本下次啟動清掉"
    again.remove(sid)
    files = lambda: sorted(f.name for f in (tmp_path / "sounds").glob(f"{sid}*.wav"))  # noqa: E731
    assert files() == []
    again.restore(sid)
    assert files() == sorted([f"{sid}.wav", f"{sid}-{v['vid']}.wav", f"{sid}.src.wav"])
