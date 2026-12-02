"""兩種模式、控制中心、RVC 橋接、網頁 API 的測試。

RVC 部分用真的 rvc_bridge/rvc_server.py + 假模型（tests/fake_rvc.py，原音輸出），
透過真的 TCP 連線，驗證區塊切割、緩衝、交叉淡化到播放器的整條路。需要 torch + torchaudio。
"""
import socket
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "rvc_bridge")]

torch = pytest.importorskip("torch")
pytest.importorskip("torchaudio")

import fake_rvc  # noqa: E402
import fake_tts_server  # noqa: E402
import rvc_server  # noqa: E402
from app.config import Config, RVCCfg  # noqa: E402
from app.controller import Controller  # noqa: E402
from app.rvc_client import RVCClient, RVCError  # noqa: E402
from app.tts_client import TTSClient  # noqa: E402
from app.voices import VoiceBank  # noqa: E402

FRAME = 512


# ---------------- 共用 ----------------
def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope="module")
def rvc_port(tmp_path_factory):
    port = free_port()
    engine = rvc_server.Engine(str(tmp_path_factory.mktemp("rvc")), rvc_module=fake_rvc.module, config=fake_rvc.config)
    threading.Thread(target=rvc_server.serve, args=(engine, "127.0.0.1", port), daemon=True).start()
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.05)
    return port


@pytest.fixture(scope="module")
def tts_url():
    srv, url = fake_tts_server.start()
    yield url
    srv.shutdown()


@pytest.fixture()
def voice_dir(tmp_path):
    def make(key, gsv=False, rvc=False, index=False, hotkey=None):
        d = tmp_path / "voices" / key
        d.mkdir(parents=True)
        (d / "voice.yaml").write_text(f"name: {key.title()}\n" + (f"hotkey: {hotkey}\n" if hotkey else ""), encoding="utf-8")
        if gsv:
            (d / "ref.wav").write_bytes(fake_tts_server.wav_header(data_size=0))
            (d / "ref.txt").write_text("測試", encoding="utf-8")
        if rvc:
            (d / "rvc").mkdir()
            (d / "rvc" / "model.pth").write_bytes(b"x")
            if index:
                (d / "rvc" / "trained_IVF.index").write_bytes(b"x")   # 不能用的
                (d / "rvc" / "added_IVF.index").write_bytes(b"x")
    make("alice", gsv=True, hotkey="f1")
    make("bob", gsv=True, rvc=True, index=True)
    make("carol", rvc=True)
    (tmp_path / "voices" / "empty").mkdir()
    return tmp_path / "voices"


class FakePlayer:
    output_sr = 48000

    def __init__(self):
        self.chunks, self.cleared = [], 0
        self._lock = threading.Lock()

    def push(self, sr, pcm):
        with self._lock:
            self.chunks.append((sr, pcm))

    def clear(self):
        self.cleared += 1

    def trim(self, s):
        pass

    monitor = None
    monitor_volume = 0.6
    monitor_device = "default"
    output_choice = "auto"
    main_volume = 1.0

    def set_main_volume(self, v):
        self.main_volume = v
    monitor_broken = False

    def set_monitor(self, on):
        if on and self.monitor_broken:
            raise ValueError("系統預設的播放裝置是 VB-Cable")
        self.monitor = object() if on else None

    def set_monitor_volume(self, v):
        self.monitor_volume = v

    @property
    def is_playing(self):
        return False

    def audio(self):
        with self._lock:
            return np.concatenate([p for _, p in self.chunks]) if self.chunks else np.zeros(0)


class FakeSTT:
    def warmup(self):
        pass

    def transcribe(self, audio):
        return "你好"


def sine_frames(seconds, sr=16000, f=220):
    t = np.arange(int(seconds * sr)) / sr
    x = (0.4 * np.sin(2 * np.pi * f * t)).astype(np.float32)
    return [x[i:i + FRAME] for i in range(0, len(x) - FRAME + 1, FRAME)]


def wait_for(cond, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


# ---------------- 聲音庫 ----------------
def test_voicebank_modes(voice_dir, tmp_path):
    bank = VoiceBank(voice_dir, "alice", overrides_path=tmp_path / "ov.json")
    assert set(bank.voices) == {"alice", "bob", "carol"}       # empty 被略過
    a, b, c = bank.voices["alice"], bank.voices["bob"], bank.voices["carol"]
    assert a.supports("clone") and not a.supports("rvc")
    assert b.supports("clone") and b.supports("rvc") and b.rvc_index.name == "added_IVF.index"
    assert c.supports("rvc") and not c.supports("clone") and c.rvc_index is None
    assert b.sovits_path is None, "rvc/ 裡的 .pth 不能被當成 SoVITS 權重"
    assert bank.next("rvc").key == "bob" and bank.next("rvc").key == "carol" and bank.next("rvc").key == "bob"
    # 介面調整的參數會存起來、下次載入套用
    b.rvc["pitch"] = 7
    bank.save_overrides()
    assert VoiceBank(voice_dir, overrides_path=tmp_path / "ov.json").voices["bob"].rvc["pitch"] == 7


# ---------------- RVC 用戶端 ↔ 真的橋接伺服器 ----------------
def test_rvc_client_streams_continuous_audio(rvc_port, voice_dir):
    got, events = [], []
    cli = RVCClient(RVCCfg(port=rvc_port, block_time=0.2), on_audio=lambda sr, p: got.append((sr, p)),
                    on_event=events.append)
    cli.connect()
    bank = VoiceBank(voice_dir)
    info = cli.load(bank.voices["bob"], out_sr=48000)
    assert info["sr"] == 48000 and info["model_sr"] == 40000
    assert info["block_16k"] == 3200 and info["params"]["index_rate"] == 0.5

    frames = sine_frames(6.0)
    for f in frames:
        cli.feed(f)
    n_blocks = len(frames) * FRAME // 3200
    assert wait_for(lambda: len(got) >= n_blocks), f"只收到 {len(got)}/{n_blocks} 塊"
    assert {sr for sr, _ in got} == {48000}
    y = np.concatenate([p for _, p in got])
    assert len(y) == n_blocks * 9600
    # 前面 2.5 秒是暖身緩衝（extra_time），之後應該是乾淨連續的正弦波
    seg = y[len(y) // 2:]
    assert np.abs(np.diff(seg)).max() < 0.4 * 2 * np.pi * 220 / 48000 * 1.1, "區塊交界有爆音"
    assert np.sqrt(np.mean(seg ** 2)) == pytest.approx(0.4 / np.sqrt(2), rel=0.05)
    assert any(e["type"] == "rvc_stats" for e in events)

    # 熱更新音高；改區塊長度要重建緩衝
    assert cli.set_params(pitch=5)["params"]["pitch"] == 5
    info = cli.set_params(block_time=0.3)
    assert info["block_16k"] == 4800
    cli.close()


def test_rvc_client_errors(rvc_port, voice_dir):
    bank = VoiceBank(voice_dir)
    cli = RVCClient(RVCCfg(port=rvc_port), on_audio=lambda *a: None)
    with pytest.raises(RVCError, match="沒有 RVC 模型"):
        cli.load(bank.voices["alice"], 48000)
    cli.connect()
    carol = bank.voices["carol"]
    carol.rvc_pth = carol.rvc_pth.with_name("missing.pth")
    with pytest.raises(RVCError, match="找不到模型"):
        cli.load(carol, 48000)
    cli.close()
    down = RVCClient(RVCCfg(port=free_port()), on_audio=lambda *a: None)
    with pytest.raises(RVCError, match="連不到 RVC"):
        down.connect(timeout=0.5)


def test_ascii_safe_copies_chinese_paths(tmp_path):
    src = tmp_path / "小明" / "added.index"
    src.parent.mkdir()
    src.write_bytes(b"idx")
    rvc_dir = tmp_path / "rvc"
    rvc_dir.mkdir()
    out = rvc_server.ascii_safe(str(src), str(rvc_dir))
    assert all(ord(c) < 128 for c in out) and Path(out).read_bytes() == b"idx"
    assert rvc_server.ascii_safe(str(rvc_dir / "a.pth"), str(rvc_dir)) == str(rvc_dir / "a.pth")


# ---------------- 控制中心 ----------------
def make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="alice"):
    cfg = Config()
    cfg.tts.base_url = tts_url
    cfg.rvc.port = rvc_port
    cfg.rvc.block_time = 0.2
    cfg.pipeline.log_dir = str(tmp_path / "logs")
    bank = VoiceBank(voice_dir, default, overrides_path=tmp_path / "ov.json")
    events = []
    player = FakePlayer()
    ctrl = Controller(cfg, bank, player, stt_factory=FakeSTT, tts=TTSClient(cfg.tts),
                      rvc_factory=lambda **kw: RVCClient(cfg.rvc, **kw), emit=events.append)
    _ctrls.append(ctrl)
    return ctrl, player, events


_ctrls = []


@pytest.fixture(autouse=True)
def _close_rvc():
    yield
    while _ctrls:
        _ctrls.pop().rvc.close()


def test_controller_clone_then_rvc(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.set_mode("clone")
    assert ctrl.wait_idle()
    assert ctrl.backends["gsv"] == "ready" and ctrl.backends["stt"] == "ready"
    assert ctrl.status == "idle"

    ctrl.say("今天要不要打牌")
    assert wait_for(lambda: len(player.audio()) >= 16000)
    assert fake_tts_server.Handler.requests[-1]["text"] == "今天要不要打牌"
    assert wait_for(lambda: any(e.get("kind") == "speak" for e in events))

    # 克隆模式下 carol（只有 RVC）不能選
    with pytest.raises(ValueError, match="沒有語音克隆素材"):
        ctrl.select_voice("carol")
    ctrl.select_voice("bob")
    ctrl.say("換人講")
    assert wait_for(lambda: fake_tts_server.Handler.requests[-1]["text"] == "换人讲")
    assert ctrl.tts.voice.key == "bob"


def test_controller_full_flow(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.set_mode("clone")
    assert ctrl.wait_idle() and ctrl.pipeline is not None

    # 切到即時變聲：alice 沒有 RVC 素材 → 自動改用第一位有的（bob）
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle()
    assert ctrl.voices.current_key == "bob"
    assert ctrl.backends["rvc"] == "ready" and ctrl.status == "converting"
    assert ctrl.rvc.loaded_key == "bob"

    with pytest.raises(ValueError, match="沒有即時變聲素材"):
        ctrl.select_voice("alice")
    with pytest.raises(ValueError, match="試唸只能"):
        ctrl.say("你好")

    n0 = len(player.chunks)
    for f in sine_frames(1.0):
        ctrl.feed(f)
    assert wait_for(lambda: len(player.chunks) >= n0 + 4)
    assert player.chunks[-1][0] == 48000

    # 換聲音會重新載入 RVC 模型
    ctrl.select_voice("carol")
    assert ctrl.wait_idle() and ctrl.rvc.loaded_key == "carol"

    # 調音高：記到這個聲音身上、存檔、送到伺服器
    ctrl.update_settings({"pitch": 4, "threshold": -45})
    assert ctrl.wait_idle()
    assert ctrl.voices.voices["carol"].rvc["pitch"] == 4
    assert ctrl.rvc.info["params"]["pitch"] == 4 and ctrl.rvc.info["params"]["threshold"] == -45
    assert '"pitch": 4' in (tmp_path / "ov.json").read_text(encoding="utf-8")

    # 切回克隆：carol 沒有克隆素材 → 改用 alice；RVC 音訊不再送進播放器
    ctrl.set_mode("clone")
    assert ctrl.wait_idle()
    assert ctrl.voices.current_key == "alice" and ctrl.status == "idle"
    n1 = len(player.chunks)
    for f in sine_frames(0.6):
        ctrl.feed(f)
    time.sleep(0.4)
    assert len(player.chunks) == n1

    # 克隆模式的設定
    ctrl.update_settings({"segmenter_mode": "vad", "vad_silence_ms": 600, "min_chunk_length": 8, "rewrite": True})
    try:
        import silero_vad  # noqa: F401
        assert ctrl.segmenter.mode == "vad"
    except ImportError:  # 沒裝 VAD → 自動退回按住說話，並顯示錯誤
        assert wait_for(lambda: ctrl.segmenter.mode == "ptt")
        assert any("VAD" in e.get("text", "") for e in events if e.get("kind") == "error")
    assert ctrl.cfg.tts.min_chunk_length == 8
    with pytest.raises(ValueError, match="未知設定"):
        ctrl.update_settings({"bogus": 1})

    snap = ctrl.snapshot()
    assert snap["mode"] == "clone" and snap["settings"]["vad_silence_ms"] == 600
    assert {v["key"]: (v["gsv"], v["rvc"]) for v in snap["voices"]} == {
        "alice": (True, False), "bob": (True, True), "carol": (False, True)}


def test_controller_backends_down(voice_dir, tmp_path):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, f"http://127.0.0.1:{free_port()}", free_port())
    ctrl.set_mode("clone")
    assert ctrl.wait_idle()
    assert ctrl.backends["gsv"] == "down" and ctrl.status == "error"
    logs = [e.get("text", "") for e in events if e.get("type") == "log"]
    assert any("找不到引擎資料夾" in t for t in logs) and not any(".bat" in t for t in logs)
    assert ctrl.snapshot()["engines"] == {"gsv": False, "rvc": False}
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle()
    assert ctrl.backends["rvc"] == "down" and ctrl.status == "error"


def test_rvc_server_restart_is_detected(voice_dir, tmp_path, tts_url):
    port = free_port()
    engine = rvc_server.Engine(str(tmp_path), rvc_module=fake_rvc.module, config=fake_rvc.config)
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    conns = []

    def one_client():
        conn, _ = srv.accept()
        conns.append(conn)
        try:
            rvc_server.handle_client(conn, engine)
        except (ConnectionError, OSError):
            pass

    threading.Thread(target=one_client, daemon=True).start()
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, port, default="bob")
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle() and ctrl.backends["rvc"] == "ready"
    conns[0].shutdown(socket.SHUT_RDWR)   # 模擬 RVC 伺服器視窗被關掉
    conns[0].close()
    assert wait_for(lambda: ctrl.backends["rvc"] == "down")
    assert ctrl.status == "error"
    srv.close()


# ---------------- 網頁 API ----------------
def test_web_api(voice_dir, tmp_path, tts_url, rvc_port):
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    hub = EventHub()
    ctrl._emit_cb = hub.publish
    client = TestClient(create_app(ctrl, hub))

    r = client.get("/")
    assert r.status_code == 200 and "voice-clone-live" in r.text and "即時變聲" in r.text
    assert client.post("/api/mode", json={"mode": "clone"}).json()["ok"]
    assert ctrl.wait_idle()
    st = client.get("/api/state").json()
    assert st["mode"] == "clone" and st["backends"]["gsv"] == "ready"

    r = client.post("/api/mode", json={"mode": "karaoke"})
    assert r.status_code == 400 and "未知模式" in r.json()["error"]
    assert client.post("/api/settings", json={"speed_factor": 1.2}).json()["ok"]
    assert ctrl.cfg.tts.speed_factor == 1.2
    assert client.post("/api/ptt", json={"down": True}).json()["ok"] and ctrl.segmenter.ui_pressed.is_set()
    client.post("/api/ptt", json={"down": False})
    assert not ctrl.segmenter.ui_pressed.is_set()
    assert client.post("/api/say", json={"text": ""}).status_code == 400

    with client.websocket_connect("/ws") as ws:
        first = ws.receive_json()
        assert first["type"] == "state" and first["voice"] == "alice"
        client.post("/api/voice", json={"key": "bob"})
        for _ in range(50):
            ev = ws.receive_json()
            if ev["type"] == "state" and ev["voice"] == "bob":
                break
        else:
            pytest.fail("WebSocket 沒收到切換後的狀態")


# ---------------- 熱插拔與聲音包 ----------------
def _zip_voice(src_dir, out):
    import zipfile
    with zipfile.ZipFile(out, "w") as zf:
        for f in src_dir.rglob("*"):
            if f.is_file():
                zf.write(f, f"{src_dir.name}/{f.relative_to(src_dir).as_posix()}")
    return out


def test_hot_plug_reloads_current_rvc_voice(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="bob")
    changed = []
    ctrl.on_voices_changed = lambda: changed.append(1)
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle() and ctrl.rvc.loaded_key == "bob"

    (voice_dir / "bob" / "rvc" / "model.pth").write_bytes(b"new model")   # 換模型檔
    ctrl.voices.rescan()
    ctrl._voices_changed(ctrl.voices.rescan())
    assert ctrl.wait_idle()
    assert ctrl.rvc.loaded_key == "bob" and changed
    assert any("更新了 Bob" in e.get("text", "") for e in events)

    import shutil
    shutil.rmtree(voice_dir / "bob")                                        # 目前的聲音被移除
    ctrl._voices_changed(ctrl.voices.rescan())
    assert ctrl.wait_idle()
    assert ctrl.voices.current_key is None or ctrl.voices.current.has_rvc
    assert ctrl.snapshot()["voices"] and all(v["key"] != "bob" for v in ctrl.snapshot()["voices"])


def test_engine_autostart_is_used_when_backend_down(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    calls = []

    class FakeEngine:
        label = "GPT-SoVITS"
        ready = False

        def start(self):
            calls.append("start")
            return True

        def wait_ready(self, timeout):
            calls.append("wait")
            raise RuntimeError("GPT-SoVITS 啟動失敗。最後一行：CUDA out of memory")

    ctrl.engines = {"gsv": FakeEngine()}
    ctrl.set_mode("clone")
    assert ctrl.wait_idle()
    assert calls == ["start", "wait"] and ctrl.backends["gsv"] == "down" and ctrl.status == "error"
    assert any("out of memory" in e.get("text", "") for e in events)


def test_web_voice_pack_api(voice_dir, tmp_path, tts_url, rvc_port):
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    hub = EventHub()
    client = TestClient(create_app(ctrl, hub, data_dir=tmp_path / "data"))

    src = tmp_path / "pack" / "dana"
    src.mkdir(parents=True)
    (src / "voice.yaml").write_text("name: 卡蘿\nhotkey: f4\n", encoding="utf-8")
    (src / "rvc").mkdir()
    (src / "rvc" / "m.pth").write_bytes(b"x")
    body = _zip_voice(src, tmp_path / "dana.zip").read_bytes()

    r = client.post("/api/voices/import?name=dana.zip", content=body)
    assert r.json() == {"ok": True, "key": "dana"} and "dana" in ctrl.voices.voices
    r = client.post("/api/voices/import?name=dana.zip", content=body)
    assert r.status_code == 409 and r.json()["exists"] == "dana"
    assert client.post("/api/voices/import?name=dana.zip&replace=true", content=body).json()["ok"]
    r = client.post("/api/voices/import?name=x.zip", content=b"garbage")
    assert r.status_code == 400 and "zip" in r.json()["error"]

    r = client.get("/api/voices/dana/export")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip" and r.content[:2] == b"PK"
    assert not list((tmp_path / "data" / "exports").glob("*.zip"))      # 傳完就刪
    assert client.get("/api/voices/nobody/export").status_code == 404

    tid = client.post("/api/voices/dana/delete").json()["trash"]
    assert "dana" not in ctrl.voices.voices
    assert client.post("/api/voices/restore", json={"trash": tid}).json() == {"ok": True, "key": "dana"}
    assert client.post("/api/voices/restore", json={"trash": tid}).status_code == 404

    # 其他網站不能呼叫本機 API（瀏覽器跨站請求一定帶 Origin）
    r = client.post("/api/voices/dana/delete", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and "dana" in ctrl.voices.voices
    ok = client.post("/api/settings", json={"speed_factor": 1.1}, headers={"Origin": "http://testserver"})
    assert ok.json()["ok"]
    st = client.get("/api/state").json()
    assert {"key", "text"} <= set((st["voice_problems"] or [{"key": 1, "text": 1}])[0])


def test_legacy_rvc_api_gives_continuous_audio(tmp_path):
    """RVC1006 整合包的舊版 infer() 介面：一樣要輸出連續、無爆音的正弦波。"""
    engine = rvc_server.Engine(str(tmp_path), rvc_module=fake_rvc.legacy_module, config=fake_rvc.config)
    pth = tmp_path / "m.pth"
    pth.write_bytes(b"x")
    info = engine.load({"pth": str(pth), "out_sr": 48000, "block_time": 0.2, "f0method": "fcpe"})
    assert engine.legacy and info["model_sr"] == 40000 and "fcpe" not in info["f0methods"]
    x = np.concatenate(sine_frames(6.0))
    B = engine.block16
    y = np.concatenate([engine.process(x[i:i + B]) for i in range(0, len(x) - B + 1, B)])
    assert len(y) == (len(x) // B) * engine.block_frame
    seg = y[len(y) // 2:]
    assert np.abs(np.diff(seg)).max() < 0.4 * 2 * np.pi * 220 / 48000 * 1.1, "區塊交界有爆音"
    assert np.sqrt(np.mean(seg ** 2)) == pytest.approx(0.4 / np.sqrt(2), rel=0.05)
    assert set(engine.rvc.f0_methods) == {"rmvpe"}          # 舊版沒有 fcpe，自動改用 rmvpe


def test_monitor_toggle_is_remembered(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.prefs_path = tmp_path / "prefs.json"
    assert ctrl.snapshot()["settings"]["monitor"] is False
    ctrl.update_settings({"monitor": True, "monitor_volume": 1.7})
    st = ctrl.snapshot()["settings"]
    assert st["monitor"] is True and st["monitor_volume"] == 1.0          # 音量夾在 0–1

    ctrl2, player2, events2 = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl2.prefs_path = ctrl.prefs_path
    ctrl2.load_prefs()                                                       # 下次開啟記得
    assert player2.monitor is not None and player2.monitor_volume == 1.0

    ctrl3, player3, events3 = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl3.prefs_path = ctrl.prefs_path
    player3.monitor_broken = True
    ctrl3.load_prefs()                                                       # 打不開也不能讓程式起不來
    assert player3.monitor is None and any("側音" in e.get("text", "") for e in events3)
    with pytest.raises(ValueError, match="VB-Cable"):
        ctrl3.update_settings({"monitor": True})


def test_language_choice_sets_stt_and_tts(voice_dir, tmp_path, tts_url, rvc_port):
    from app.pipeline import Pipeline
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.prefs_path = tmp_path / "prefs.json"
    ctrl.update_settings({"language": "ja"})
    assert ctrl.cfg.tts.text_lang == "ja" and ctrl.cfg.stt.language == "ja"
    assert ctrl.snapshot()["settings"]["language"] == "ja"
    pipe = Pipeline(FakeSTT(), ctrl.tts, player, ctrl.voices, ctrl.cfg)
    assert pipe._prepare("今日は難しい") == "今日は難しい"          # 日文漢字不能被轉成簡體
    ctrl.update_settings({"language": "auto"})
    assert ctrl.cfg.stt.language is None
    assert pipe._prepare("今日は難しい") == "今日は難しい"          # 自動偵測時看到假名也不轉
    assert pipe._prepare("這個遊戲") == "这个游戏"
    ctrl.update_settings({"language": "zh"})
    assert pipe._prepare("這個遊戲") == "这个游戏"
    with pytest.raises(ValueError, match="不支援"):
        ctrl.update_settings({"language": "klingon"})

    ctrl2, *_ = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl2.prefs_path = ctrl.prefs_path
    ctrl2.load_prefs()
    assert ctrl2.cfg.tts.text_lang == "zh" and ctrl2.cfg.stt.language == "zh"
