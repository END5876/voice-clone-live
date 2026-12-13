"""音效板「新增音效」的進階流程：網址下載（yt-dlp）、只取一段、去掉背景音樂（UVR5）。

yt-dlp 用 tests/fake_ytdlp.py 代替；RVC 用真的 rvc_server.Engine + 假模型（tests/fake_rvc.py）。
"""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "rvc_bridge")]

pytest.importorskip("torch")
pytest.importorskip("torchaudio")

import fake_rvc  # noqa: E402
import rvc_server  # noqa: E402
from app import ytdl  # noqa: E402
from app.controller import parse_time  # noqa: E402
from test_modes import _close_rvc, _read_wav, _wav16k, make_ctrl, rvc_port, tts_url, voice_dir, wait_for  # noqa: E402,F401

FAKE = str(ROOT / "tests" / "fake_ytdlp.py")


@pytest.fixture()
def fake_tool(monkeypatch):
    """yt-dlp 換成假的；記下自動更新被叫了幾次。"""
    updates = []
    monkeypatch.setattr(ytdl, "exe", lambda tool_dir=None: Path(sys.executable))
    monkeypatch.setattr(ytdl, "_args", lambda tool, url, work: [sys.executable, "-X", "utf8", FAKE,
                                                                 "-P", str(work.resolve()), "--", url])
    monkeypatch.setattr(ytdl, "update", lambda tool: updates.append(1) or True)
    return updates


def test_parse_time():
    assert parse_time(None) is None and parse_time("") is None and parse_time("  ") is None
    assert parse_time("83") == 83 and parse_time("7.5") == 7.5 and parse_time(12) == 12
    assert parse_time("1:23") == 83 and parse_time("1:02:03") == 3723 and parse_time("0:01.5") == 1.5
    assert parse_time("1：23") == 83, "全形冒號也要認得"
    for bad in ("abc", "1:", ":5", "1:2:3:4", "-3"):
        with pytest.raises(ValueError):
            parse_time(bad, "開始時間")


def test_rvc_server_clip_and_uvr(tmp_path):
    engine = rvc_server.Engine(str(tmp_path), rvc_module=fake_rvc.module, config=fake_rvc.config,
                               offline=fake_rvc.offline)
    pth = tmp_path / "m.pth"
    pth.write_bytes(b"x")
    engine.load({"pth": str(pth), "block_time": 0.2})
    src = str(_wav16k(tmp_path / "in.wav", 3.0))
    n = len(fake_rvc.uvr_calls)

    # 只取 0.5～2 秒＋去背景聲；剪好的音檔留在 pre（調整音高用）
    pre = tmp_path / "pre.wav"
    info = engine.convert({"src": src, "dst": str(tmp_path / "out.wav"), "start": 0.5, "end": 2.0, "uvr": True,
                           "pre": str(pre)})
    assert info["seconds"] == 1.5 and info["pre"] == str(pre) and len(fake_rvc.uvr_calls) == n + 1
    sr, p = _read_wav(pre)
    assert sr == 44100 and abs(len(p) - 1.5 * 44100) < 10, "剪好的音檔用 44.1 kHz、長度對"
    assert 0.15 < np.abs(p).max() / 32768 < 0.25, "是去過背景聲（假的 UVR 會減半）的版本"
    assert fake_rvc.Pipeline.last_args["src"] == str(pre)
    assert not list(tmp_path.glob("out.wav.uvr*")), "UVR 的暫存資料夾要清掉"

    # 只剪、不去背景聲、沒要 pre：暫存的剪輯檔用完就刪
    info = engine.convert({"src": src, "dst": str(tmp_path / "o2.wav"), "start": 2.0})
    assert info["seconds"] == 1.0 and info["pre"] is None and len(fake_rvc.uvr_calls) == n + 1
    assert not (tmp_path / "o2.wav.pre.wav").exists()

    with pytest.raises(ValueError, match="晚"):
        engine.convert({"src": src, "dst": str(tmp_path / "o3.wav"), "start": 2, "end": 1})
    with pytest.raises(ValueError, match="超過"):
        engine.convert({"src": src, "dst": str(tmp_path / "o3.wav"), "start": 10})
    quiet = str(_wav16k(tmp_path / "q.wav", 2.0, amp=0.005))   # 去掉背景聲後幾乎沒聲音
    with pytest.raises(ValueError, match="只有音樂"):
        engine.convert({"src": quiet, "dst": str(tmp_path / "o4.wav"), "uvr": True})


def test_ytdl_download(tmp_path, fake_tool):
    seen = []
    path, title, dur = ytdl.download("https://ok/watch?v=1", tmp_path / "w", seen.append)
    assert path.name == "input.webm" and path.is_file() and title == "測試影片 v1.2" and dur == 2.0
    assert seen == [0.0, 50.0, 100.0]

    with pytest.raises(ytdl.DownloadError, match="不公開"):
        ytdl.download("https://private/x", tmp_path / "w2")
    assert fake_tool == [], "認得的錯誤（私人影片）不用更新"
    with pytest.raises(ytdl.DownloadError, match="下載失敗：Something weird happened"):
        ytdl.download("https://weird/x", tmp_path / "w3")
    assert fake_tool == [1], "不認得的錯誤：自動更新一次再試"
    with pytest.raises(ytdl.DownloadError, match="太長"):
        ytdl.download("https://long/x", tmp_path / "w4")
    with pytest.raises(ytdl.DownloadError, match="直播"):
        ytdl.download("https://live/x", tmp_path / "w5")
    with pytest.raises(ytdl.DownloadError, match="不是網址"):
        ytdl.download("hello", tmp_path / "w6")


def test_web_convert_url(voice_dir, tmp_path, tts_url, rvc_port, monkeypatch, fake_tool):
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="bob")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ctrl, "tool_status", lambda: {"url": True, "uvr": True})
    client = TestClient(create_app(ctrl, EventHub(), data_dir="data"))
    body = {"start": "0:00.5", "end": "1.5", "uvr": True}

    def download():
        assert client.post("/api/convert-url", json={"url": "https://ok/watch?v=1"}).json()["ok"]
        assert wait_for(lambda: ctrl.convert_state.get("state") in ("ready", "fail"), 20)
        assert ctrl.convert_state["state"] == "ready", ctrl.convert_state

    assert client.get("/api/convert/source").status_code == 404
    assert client.post("/api/convert-url", json={"url": "hello"}).status_code == 400

    # 第一步只下載：狀態變 ready，介面可以拿檔案來畫波形、試聽（支援 Range）
    download()
    st = ctrl.snapshot()["convert"]
    assert st["name"] == "測試影片 v1.2" and st["duration"] == 2.0 and not ctrl.snapshot()["sounds"]
    r = client.get("/api/convert/source")
    assert r.status_code == 200 and r.content[:4] == b"RIFF" and r.headers["content-type"] == "audio/webm"
    r = client.get("/api/convert/source", headers={"Range": "bytes=0-3"})
    assert r.status_code == 206 and r.content == b"RIFF"

    # 第二步：語音克隆模式不能轉、時間寫錯要說清楚，下載好的檔案還留著
    r = client.post("/api/convert/source", json=body)
    assert r.status_code == 400 and "即時變聲" in r.json()["error"]
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle()
    for bad, word in (({**body, "start": "abc"}, "看不懂"), ({**body, "start": "1:00", "end": "0:30"}, "晚")):
        r = client.post("/api/convert/source", json=bad)
        assert r.status_code == 400 and word in r.json()["error"], r.text
    assert ctrl.snapshot()["convert"]["state"] == "ready"

    # 不要了：檔案刪掉、狀態清掉
    assert client.post("/api/convert/discard").json()["ok"]
    assert ctrl.snapshot()["convert"] == {} and client.get("/api/convert/source").status_code == 404
    assert not any((tmp_path / "data" / "convert").glob("*"))
    r = client.post("/api/convert/source", json=body)
    assert r.status_code == 400 and "重新貼" in r.json()["error"]

    n = len(fake_rvc.uvr_calls)
    download()
    assert client.post("/api/convert/source", json=body).json()["ok"]
    assert wait_for(lambda: ctrl.convert_state.get("state") in ("done", "fail"), 20) and ctrl.wait_idle(20)
    st = ctrl.snapshot()
    assert st["convert"]["state"] == "done", st["convert"]
    assert st["tools"] == {"url": True, "uvr": True}
    d = st["sounds"][0]
    assert d["name"] == "測試影片 v1.2", "用影片標題當名字（不能把 .2 當副檔名切掉）"
    assert abs(d["seconds"] - 1.0) < 0.05 and d["repitch"] and len(fake_rvc.uvr_calls) == n + 1
    assert (tmp_path / "sounds" / f"{d['id']}.src.wav").is_file(), "留的是剪好、去過背景聲的版本"
    assert not any((tmp_path / "data" / "convert").glob("*")), "下載的檔案轉完要清掉"

    # 調整音高拿留下來的版本轉：不再剪、不再去背景聲
    assert client.post(f"/api/sounds/{d['id']}/pitch", json={"pitch": 3}).json()["ok"]
    assert ctrl.wait_idle(20)
    st = ctrl.snapshot()
    assert st["convert"]["state"] == "done" and abs(st["sounds"][0]["seconds"] - 1.0) < 0.05
    assert len(fake_rvc.uvr_calls) == n + 1

    # 上傳的音檔也能剪、去背景聲
    wav = _wav16k(tmp_path / "s.wav", 2.0).read_bytes()
    assert client.post("/api/convert?name=歌.wav&start=1&uvr=true", content=wav).json()["ok"]
    assert ctrl.wait_idle(20)
    st = ctrl.snapshot()
    assert st["convert"]["state"] == "done" and st["sounds"][-1]["name"] == "歌"
    assert abs(st["sounds"][-1]["seconds"] - 1.0) < 0.05 and len(fake_rvc.uvr_calls) == n + 2

    # 選別的聲音：不用是目前選的，語音克隆模式也行；做完目前的聲音不變
    assert client.post("/api/convert", params={"name": "a.wav", "voice": "carol", "pitch": 7}, content=wav).json()["ok"]
    assert ctrl.wait_idle(20)
    d = ctrl.snapshot()["sounds"][-1]
    assert (d["voice"], d["voice_key"], d["pitch"]) == ("Carol", "carol", 7)
    assert ctrl.voices.voices["carol"].rvc["pitch"] == 0, "不能動到聲音本身的音高"
    assert not fake_rvc.Pipeline.last_args["index"], "要用 carol 的模型（沒有索引）"
    assert ctrl.voices.current_key == "bob" and ctrl.rvc.loaded_key == "bob", "做完要換回目前的聲音"
    ctrl.set_mode("clone")
    assert ctrl.wait_idle()
    download()
    for key, word in (("nope", "找不到"), ("alice", "沒有即時變聲模型")):
        r = client.post("/api/convert/source", json={"voice": key})
        assert r.status_code == 400 and word in r.json()["error"], r.text
    r = client.post("/api/convert/source", json={"voice": "carol", "pitch": "abc"})
    assert r.status_code == 400 and "音高" in r.json()["error"]
    assert ctrl.snapshot()["convert"]["state"] == "ready", "選錯聲音時下載好的還留著"
    assert client.post("/api/convert/source", json={"voice": "carol", "pitch": -30}).json()["ok"]
    assert ctrl.wait_idle(20) and ctrl.snapshot()["convert"]["state"] == "done"
    assert ctrl.snapshot()["sounds"][-1]["pitch"] == -24, "超過範圍要夾到 ±24"
    assert ctrl.snapshot()["sounds"][-1]["voice_key"] == "carol" and ctrl.mode == "clone"
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle()

    # 下載失敗：狀態變失敗、原因看得懂
    assert client.post("/api/convert-url", json={"url": "https://private/x"}).json()["ok"]
    assert wait_for(lambda: ctrl.convert_state.get("state") == "fail", 10)
    assert "不公開" in ctrl.convert_state["text"]

    # 沒有模型就不能勾去背景聲（下載好的還留著，可以不勾再試）
    download()
    monkeypatch.setattr(ctrl, "tool_status", lambda: {"url": True, "uvr": False})
    r = client.post("/api/convert/source", json=body)
    assert r.status_code == 400 and "重新解壓" in r.json()["error"]
    assert ctrl.snapshot()["convert"]["state"] == "ready"

    # 下載好、還沒剪的時候改成上傳音檔：下載的那個丟掉
    assert client.post("/api/convert?name=b.wav", content=wav).json()["ok"]
    assert ctrl.wait_idle(20) and ctrl.source_path() is None and ctrl.snapshot()["convert"]["state"] == "done"


def test_raw_sound_keeps_original_audio(voice_dir, tmp_path, tts_url, rvc_port, monkeypatch, fake_tool):
    """不變聲的音效：語音克隆模式也能加、不經過引擎；之後可以選一個聲音轉換。"""
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="alice")   # alice 沒有 RVC
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ctrl, "tool_status", lambda: {"url": True, "uvr": True})
    client = TestClient(create_app(ctrl, EventHub(), data_dir="data"))
    wav = _wav16k(tmp_path / "s.wav", 2.0).read_bytes()

    def add(**q):
        r = client.post("/api/convert", params={"raw": "true", **q}, content=wav)
        assert r.json()["ok"], r.text
        assert wait_for(lambda: ctrl.convert_state.get("state") in ("done", "fail"), 20)
        assert not any((tmp_path / "data" / "convert").glob("*")), "暫存檔要清掉"
        return ctrl.snapshot()

    st = add(name="鈴聲.wav")
    d = st["sounds"][0]
    assert st["convert"]["state"] == "done" and d["name"] == "鈴聲" and d["raw"] and d["repitch"]
    assert d["voice"] == "" and d["pitch"] is None and abs(d["seconds"] - 2.0) < 0.05
    assert not ctrl.rvc.connected, "不變聲不用啟動引擎"
    sr, x = _read_wav(ctrl.sounds.path(d["id"]))
    peak = np.fft.rfftfreq(len(x), 1 / sr)[np.abs(np.fft.rfft(x)).argmax()]
    assert sr == 48000 and abs(peak - 220) < 2, "音高跟原本的一樣"
    assert ctrl.sounds.src_path(d["id"]).read_bytes() == wav, "留著原始檔"

    d = add(name="剪.wav", start="0.5", end="1.2")["sounds"][1]
    assert abs(d["seconds"] - 0.7) < 0.02
    sr, x = _read_wav(ctrl.sounds.src_path(d["id"]))
    assert abs(len(x) / sr - 0.7) < 0.02, "留的是剪好的那段"

    st = add(name="x.wav", start="10")
    assert st["convert"]["state"] == "fail" and "超過" in st["convert"]["text"]
    r = client.post("/api/convert?name=x.txt&raw=true", content=b"\x00" * 1000)
    assert r.json()["ok"] and wait_for(lambda: ctrl.convert_state.get("state") == "fail")
    assert "讀不了" in ctrl.convert_state["text"]

    assert client.post("/api/convert-url", json={"url": "https://ok/watch?v=1"}).json()["ok"]
    assert wait_for(lambda: ctrl.convert_state.get("state") == "ready", 20)
    assert client.post("/api/convert/source", json={"raw": True}).json()["ok"]
    assert wait_for(lambda: ctrl.convert_state.get("state") in ("done", "fail"), 20)
    assert ctrl.snapshot()["sounds"][-1]["name"] == "測試影片 v1.2" and len(ctrl.sounds.items) == 3

    # 之後想變聲：要選聲音；轉完就不再是「不變聲」
    r = client.post(f"/api/sounds/{d['id']}/pitch", json={"pitch": 3})
    assert r.status_code == 400 and "選一個聲音" in r.json()["error"]
    assert client.post(f"/api/sounds/{d['id']}/pitch", json={"pitch": 3, "voice": "bob"}).json()["ok"]
    assert ctrl.wait_idle(20)
    d = ctrl.sounds.get(d["id"])
    assert "raw" not in d and d["voice_key"] == "bob" and d["pitch"] == 3 and ctrl.convert_state["state"] == "done"


def test_draft_multi_voice(voice_dir, tmp_path, tts_url, rvc_port, monkeypatch, fake_tool):
    """新增音效的草稿：一次轉好幾個聲音、先試聽再加入；剪片段和去背景聲只做一次；之後再加版本、重轉某個版本。"""
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="bob")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ctrl, "tool_status", lambda: {"url": True, "uvr": True})
    client = TestClient(create_app(ctrl, EventHub(), data_dir="data"))
    wav = _wav16k(tmp_path / "s.wav", 2.0).read_bytes()
    draft_dir = tmp_path / "sounds" / "_draft"

    def upload(name="歌.wav"):
        r = client.post("/api/convert/upload", params={"name": name}, content=wav)
        assert r.json()["ok"], r.text
        assert ctrl.snapshot()["convert"]["state"] == "ready"

    def convert(items, **prep):
        r = client.post("/api/draft", json={**prep, "items": items})
        assert r.json()["ok"], r.text
        assert wait_for(lambda: not ctrl.snapshot()["draft"]["busy"], 30) and ctrl.wait_idle(20)
        return ctrl.snapshot()["draft"]

    r = client.post("/api/draft", json={"items": [{"voice": ""}]})
    assert r.status_code == 400 and "重新選" in r.json()["error"]

    # 只有原聲、不去背景聲：不用啟動引擎
    upload("鈴聲.wav")
    assert client.get("/api/convert/source").status_code == 200, "上傳的也拿得到，給介面畫波形"
    d = convert([{"voice": ""}], start="0.5", end="1.2")
    assert [it["state"] for it in d["items"]] == ["done"] and abs(d["items"][0]["seconds"] - 0.7) < 0.02
    assert not ctrl.rvc.connected and ctrl.snapshot()["sounds"] == [], "還沒按加入不能進音效板"
    assert client.get("/api/convert/source").status_code == 200, "開始轉換後還能回去改片段"
    assert client.post("/api/draft/commit", json={}).json()["ok"]
    s = ctrl.snapshot()["sounds"][0]
    assert s["name"] == "鈴聲" and s["raw"] and len(s["versions"]) == 1 and not draft_dir.exists()

    # 三個聲音一次轉：去背景聲只做一次；音高沒給＝那個聲音的設定
    upload()
    n = len(fake_rvc.uvr_calls)
    items = [{"voice": "bob", "pitch": 3}, {"voice": "carol"}, {"voice": ""}]
    d = convert(items, start="0:00.5", end="1.5", uvr=True)
    assert [(it["voice_key"], it["pitch"], it["state"]) for it in d["items"]] == [
        ("bob", 3, "done"), ("carol", 0, "done"), ("", None, "done")], d
    assert len(fake_rvc.uvr_calls) == n + 1 and d["uvr"] and d["start"] == 0.5
    r = client.get(f"/api/draft/{d['items'][0]['n']}/file")
    assert r.status_code == 200 and r.content[:4] == b"RIFF"
    assert client.get("/api/draft/99/file").status_code == 404
    assert ctrl.voices.current_key == "bob"

    # 改 bob 的音高、不要 carol：只有 bob 重轉，原聲照樣留著，不再去背景聲
    first = {it["voice_key"]: it["n"] for it in d["items"]}
    d = convert([{"voice": "bob", "pitch": 5}, {"voice": ""}], start="0:00.5", end="1.5", uvr=True)
    got = {it["voice_key"]: it["n"] for it in d["items"]}
    assert got[""] == first[""] and got["bob"] != first["bob"] and len(fake_rvc.uvr_calls) == n + 1
    assert fake_rvc.Pipeline.last_args["pitch"] == 5

    for bad, word in (({"voice": "alice"}, "沒有即時變聲模型"), ({"voice": "nope"}, "找不到"),
                      ({"voice": "bob", "pitch": "x"}, "音高")):
        r = client.post("/api/draft", json={"start": "0:00.5", "end": "1.5", "uvr": True, "items": [bad]})
        assert r.status_code == 400 and word in r.json()["error"], r.text
    r = client.post("/api/draft", json={"items": []})
    assert r.status_code == 400

    # 加入：只要勾的；原始音檔留剪好、去過背景聲的那段
    r = client.post("/api/draft/commit", json={"keep": [got["bob"]]})
    assert r.json()["ok"] and r.json()["count"] == 1
    s = ctrl.snapshot()["sounds"][1]
    assert s["name"] == "歌" and s["voice_key"] == "bob" and s["pitch"] == 5 and len(s["versions"]) == 1
    sr, x = _read_wav(ctrl.sounds.src_path(s["id"]))
    assert abs(len(x) / sr - 1.0) < 0.05 and ctrl.snapshot()["draft"] is None
    r = client.post("/api/draft/commit", json={})
    assert r.status_code == 400 and "重新新增" in r.json()["error"]

    # 既有的音效加聲音版本：不再剪、不再去背景聲；加好的變成現在選的
    sid = s["id"]
    assert client.post(f"/api/sounds/{sid}/draft", json={}).json()["ok"]
    d = convert([{"voice": "carol", "pitch": -4}, {"voice": ""}])
    assert d["target"] == sid and len(fake_rvc.uvr_calls) == n + 1
    assert all(abs(it["seconds"] - 1.0) < 0.05 for it in d["items"])
    assert client.post("/api/draft/commit", json={}).json()["added"]
    s = ctrl.snapshot()["sounds"][1]
    assert [v["voice_key"] for v in s["versions"]] == ["bob", "carol", ""] and s["voice_key"] == "carol"

    # 重轉某個版本：原本的先放進去（可以先聽）、音高一樣的不重轉；按加入換掉那個版本
    assert client.post(f"/api/sounds/{sid}/draft", json={"vid": ""}).json()["ok"]
    d = ctrl.snapshot()["draft"]
    assert d["replace"] == "" and d["items"][0]["state"] == "done" and d["items"][0]["pitch"] == 5
    d = convert([{"voice": "bob", "pitch": -2}])
    assert client.post("/api/draft/commit", json={}).json()["replace"]
    s = ctrl.snapshot()["sounds"][1]
    assert s["versions"][0]["pitch"] == -2 and len(s["versions"]) == 3 and s["voice_key"] == "carol"

    # 選版本、下載指定版本、刪除與復原
    vid = s["versions"][2]["vid"]
    assert client.post(f"/api/sounds/{sid}/version", json={"vid": vid}).json()["ok"]
    assert ctrl.snapshot()["sounds"][1]["raw"]
    r = client.get(f"/api/sounds/{sid}/file", params={"vid": "", "download": "true"})
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert client.post(f"/api/sounds/{sid}/play").json()["ok"] and ctrl.fx_playing == sid
    assert client.post(f"/api/sounds/{sid}/version/delete", json={"vid": vid}).json()["ok"]
    assert ctrl.fx_playing is None, "刪掉正在播的版本要停"
    assert len(ctrl.snapshot()["sounds"][1]["versions"]) == 2
    assert client.post(f"/api/sounds/{sid}/version/restore", json={"vid": vid}).json()["ok"]
    assert len(ctrl.snapshot()["sounds"][1]["versions"]) == 3
    assert client.post(f"/api/sounds/{sid}/version", json={"vid": "zzz"}).status_code == 404

    # 沒留原始音檔的舊音效不能加版本；不要了＝草稿整個刪掉
    old = ctrl.sounds.add(_wav16k(tmp_path / "o.wav", 1.0), "舊的")
    r = client.post(f"/api/sounds/{old['id']}/draft", json={})
    assert r.status_code == 400 and "原始音檔" in r.json()["error"]
    assert client.post(f"/api/sounds/{sid}/draft", json={}).json()["ok"] and draft_dir.is_dir()
    assert client.post("/api/convert/discard").json()["ok"]
    assert ctrl.snapshot()["draft"] is None and not draft_dir.exists()
    assert ctrl.voices.current_key == "bob"
