"""兩種模式、控制中心、RVC 橋接、網頁 API 的測試。

RVC 部分用真的 rvc_bridge/rvc_server.py + 假模型（tests/fake_rvc.py，原音輸出），
透過真的 TCP 連線，驗證區塊切割、緩衝、交叉淡化到播放器的整條路。需要 torch + torchaudio。
"""
import json
import socket
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest
import torch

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
    engine = rvc_server.Engine(str(tmp_path_factory.mktemp("rvc")), rvc_module=fake_rvc.module, config=fake_rvc.config,
                               offline=fake_rvc.offline, denoiser=fake_rvc.denoiser)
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

    fx = None   # 音效板：(sr, pcm)

    fx_pos = 0.0

    def play_fx(self, sr, pcm, pos=0.0):
        self.fx, self.fx_pos = (sr, pcm), pos

    def seek_fx(self, pos):
        self.fx_pos = pos
        return self.fx is not None

    def stop_fx(self):
        self.fx = None

    @property
    def fx_playing(self):
        return self.fx is not None

    def trim(self, s):
        pass

    monitor = None
    monitor_volume = 0.6
    monitor_device = "default"
    output_choice = "auto"
    main_volume = 1.0

    def set_main_volume(self, v):
        self.main_volume = v

    auto_level = True
    level_resets = 0

    def set_auto_level(self, on):
        self.auto_level = bool(on)

    def reset_level(self):
        self.level_resets += 1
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


def test_rvc_client_drops_blocks_when_inference_falls_behind(voice_dir, tmp_path):
    """推論比區塊長度慢（顯卡被遊戲吃滿）：排隊的區塊不能越積越多，延遲要停在上限附近、聲音照樣出來。"""
    port = free_port()
    engine = rvc_server.Engine(str(tmp_path), rvc_module=fake_rvc.module, config=fake_rvc.config)
    fast, slow = engine.process, {"on": False}

    def process(x):
        if slow["on"]:
            time.sleep(0.3)          # 每塊 0.2 秒的音訊要算 0.3 秒
        return fast(x)

    engine.process = process
    threading.Thread(target=rvc_server.serve, args=(engine, "127.0.0.1", port), daemon=True).start()
    got = []
    cli = RVCClient(RVCCfg(port=port, block_time=0.2), on_audio=lambda sr, p: got.append(p))
    for _ in range(50):
        try:
            cli.connect()
            break
        except RVCError:
            time.sleep(0.05)
    cli.load(VoiceBank(voice_dir).voices["bob"], out_sr=48000)
    slow["on"] = True
    t0, worst = time.perf_counter(), 0.0
    for i, f in enumerate(sine_frames(4.0)):     # 照真的講話速度送
        cli.feed(f)
        try:
            worst = max(worst, time.perf_counter() - cli._sent_at[0])
        except IndexError:
            pass
        time.sleep(max(0.0, t0 + (i + 1) * FRAME / 16000 - time.perf_counter()))
    assert cli.dropped > 0
    assert worst < cli.MAX_LAG_S + 0.3 + 0.2, f"延遲一直累積：最久等了 {worst:.2f} 秒"
    assert len(got) >= 5, "跟不上的時候也要有聲音出來"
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


def test_index_shim_replaces_missing_neighbours_like_rvc1006():
    """新版 RVC 遇到 faiss 的 -1 整塊不用索引；換成最後一筆（舊版實際上就是這樣，距離無限大、權重接近 0）。"""
    import types

    class FakeIndex:
        ntotal = 100
        nprobe = 1

        def search(self, x, k):
            ix = np.tile(np.arange(k), (len(x), 1))
            ix[0, -2:] = -1
            score = np.ones_like(ix, dtype=np.float32)
            score[ix < 0] = np.finfo(np.float32).max
            return score, ix

    rvc = types.SimpleNamespace(index=FakeIndex())
    rvc_server._shim_index(rvc)
    rvc_server._shim_index(rvc)                     # 包兩次也只有一層
    assert isinstance(rvc.index, rvc_server._IndexShim) and not isinstance(rvc.index._index, rvc_server._IndexShim)
    score, ix = rvc.index.search(np.zeros((3, 4), np.float32), 8)
    assert (ix >= 0).all() and ix[0, -1] == 99 and ix[1, -1] == 7
    assert rvc.index.nprobe == 1                    # 其他屬性照原本的
    rvc_server._shim_index(types.SimpleNamespace(index=None))   # 沒有索引（index_rate 0）不出錯


def _process_alive(pid: int) -> bool:
    import ctypes
    k32 = ctypes.WinDLL("kernel32")
    h = k32.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    k32.GetExitCodeProcess(h, ctypes.byref(code))
    k32.CloseHandle(h)
    return code.value == 259                         # STILL_ACTIVE


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object")
def test_rvc_server_children_end_with_it(tmp_path):
    """RVC 1006 版一 import 就開 multiprocessing.Manager 子行程；伺服器被強制結束時子行程也要跟著結束，不能留在背景。"""
    import subprocess
    script = tmp_path / "server.py"
    script.write_text(
        "import subprocess, sys, time\n"
        f"sys.path.insert(0, {str(ROOT / 'rvc_bridge')!r})\n"
        "import rvc_server\n"
        "rvc_server.bind_children_to_self()\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(c.pid, flush=True)\n"
        "time.sleep(60)\n", encoding="utf-8")
    p = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True)
    child = int(p.stdout.readline())
    assert _process_alive(child)
    p.kill()
    p.wait()
    assert wait_for(lambda: not _process_alive(child), timeout=5), "伺服器結束了，子行程還在"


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
    from app.sounds import SoundBank
    ctrl = Controller(cfg, bank, player, stt_factory=FakeSTT, tts=TTSClient(cfg.tts),
                      rvc_factory=lambda **kw: RVCClient(cfg.rvc, **kw), emit=events.append,
                      sounds=SoundBank(tmp_path / "sounds"),
                      takes=SoundBank(tmp_path / "takes", index="takes.json", normalize=False))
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
    assert r.status_code == 200 and "變聲裊器" in r.text and "即時變聲" in r.text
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
    # DNS rebinding：別人的網域解析成 127.0.0.1，Origin 跟 Host 都是那個網域。讀狀態、匯出、刪除都要擋
    evil = {"Host": "evil.example:8765", "Origin": "http://evil.example:8765"}
    assert client.get("/api/state", headers=evil).status_code == 403
    assert client.get("/api/voices/dana/export", headers=evil).status_code == 403
    assert client.post("/api/voices/dana/delete", headers=evil).status_code == 403 and "dana" in ctrl.voices.voices
    for host in ("127.0.0.1:8765", "localhost:8765", "[::1]:8765"):
        assert client.get("/api/state", headers={"Host": host}).status_code == 200, host
    with pytest.raises(Exception):
        with client.websocket_connect("/ws", headers=evil):
            pass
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


def test_input_denoise_keeps_blocks_continuous(tmp_path):
    """輸入降噪（TorchGate）：16 kHz 上處理最新一塊＋交叉淡化，接縫不能有爆音；關掉、打開都不能出錯。"""
    gains = []

    def denoiser(sr, n_fft):
        assert (sr, n_fft) == (16000, 640), "照官方 GUI：n_fft = 4 × 10 ms"
        g = fake_rvc.Gate(sr, n_fft, gain=0.5)
        gains.append(g)
        return g

    engine = rvc_server.Engine(str(tmp_path), rvc_module=fake_rvc.module, config=fake_rvc.config, denoiser=denoiser)
    pth = tmp_path / "m.pth"
    pth.write_bytes(b"x")
    engine.load({"pth": str(pth), "out_sr": 48000, "block_time": 0.2})
    assert engine.tg is None and not gains, "沒打開就不載入降噪"
    x = np.concatenate(sine_frames(6.0))
    B = engine.block16

    def run(sig):
        return np.concatenate([engine.process(sig[i:i + B]) for i in range(0, len(sig) - B + 1, B)])

    max_step = 0.4 * 2 * np.pi * 220 / 48000 * 1.1
    engine.set_params({"denoise": True})
    assert len(gains) == 1 and engine.p["denoise"] is True
    y = run(x)
    seg = y[len(y) // 2:]
    assert np.abs(np.diff(seg)).max() < max_step * 0.5 + 1e-4, "降噪後區塊交界有爆音"
    assert np.sqrt(np.mean(seg ** 2)) == pytest.approx(0.2 / np.sqrt(2), rel=0.05), "降噪的結果要真的送進推論"
    cf, call = engine.cf16, gains[0].calls[-1]
    assert call[0] == (1, cf + B + 320), "只處理最新一塊（＋暖身、交叉淡化）"
    assert call[1][1] % rvc_server.NOISE_WIN == 0 and call[1][1] < engine.raw16.shape[0] // 3, "底噪參考只拿安靜的段落"

    # 底噪參考：最安靜的那幾段；完全是 0 的（剛開始、靜音門檻切掉的）不算；都是 0 就用整段
    W, n = rvc_server.NOISE_WIN, engine.raw16.shape[0] // rvc_server.NOISE_WIN
    loud = torch.ones(n)
    loud[[3, 7, 11, 15]] = 0.01                              # 安靜的段落
    loud[[0, 1]] = 0                                         # 完全是 0
    engine.raw16.zero_()
    engine.raw16[: n * W] = (loud.repeat_interleave(W) * torch.sin(torch.arange(n * W) * 0.3)).float()
    ref = engine._noise_ref()[0]
    k = max(3, (n - 2) // rvc_server.NOISE_PART)
    peaks = ref.view(-1, W).abs().max(dim=1).values
    assert ref.shape[0] == k * W and int((peaks < 0.011).sum()) == 4, "最安靜的四段都要在裡面"
    assert bool((peaks > 0).all()), "完全是 0 的段落不算"
    engine.raw16.zero_()
    assert engine._noise_ref().shape[1] == engine.raw16.shape[0]

    engine.set_params({"denoise": False})
    y = run(x)
    seg = y[len(y) // 2:]
    assert np.sqrt(np.mean(seg ** 2)) == pytest.approx(0.4 / np.sqrt(2), rel=0.05), "關掉就是原音"
    engine.set_params({"denoise": True})
    assert len(gains) == 1, "降噪模型只建一次"
    engine.set_params({"block_time": 0.25})
    assert len(gains) == 2 and engine.tg is gains[1], "換區塊長度重建緩衝時降噪照樣開著"
    run(x[: B * 3])


def test_denoise_setting_is_remembered_and_sent(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="bob")
    ctrl.prefs_path = tmp_path / "prefs.json"
    assert ctrl.snapshot()["settings"]["denoise"] is False
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle() and ctrl.rvc.info["params"]["denoise"] is False
    ctrl.update_settings({"denoise": True})
    assert ctrl.wait_idle() and ctrl.rvc.info["params"]["denoise"] is True, "開著的引擎馬上套用"
    assert json.loads(ctrl.prefs_path.read_text(encoding="utf-8"))["denoise"] is True

    ctrl2, *_ = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="carol")
    ctrl2.prefs_path = ctrl.prefs_path
    ctrl2.load_prefs()
    assert ctrl2.snapshot()["settings"]["denoise"] is True, "下次開啟記得"
    ctrl2.set_mode("rvc")
    assert ctrl2.wait_idle() and ctrl2.rvc.info["params"]["denoise"] is True, "載入聲音時一起送過去"
    ctrl2.update_settings({"denoise": False})
    assert ctrl2.wait_idle()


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


def test_auto_level_setting_is_remembered_and_resets_on_voice_change(voice_dir, tmp_path, tts_url, rvc_port):
    """自動平衡音量：介面開關記在 prefs；換聲音、換模式時重新估計響度。"""
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.prefs_path = tmp_path / "prefs.json"
    assert ctrl.snapshot()["settings"]["auto_level"] is True
    ctrl.update_settings({"auto_level": False})
    assert player.auto_level is False and ctrl.snapshot()["settings"]["auto_level"] is False

    ctrl2, player2, _ = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl2.prefs_path = ctrl.prefs_path
    ctrl2.load_prefs()
    assert player2.auto_level is False

    before = player2.level_resets
    other = next(k for k, v in ctrl2.voices.voices.items()
                 if v.supports(ctrl2.mode) and k != getattr(ctrl2.voices.current, "key", None))
    ctrl2.select_voice(other)
    assert player2.level_resets == before + 1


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


# ---------------- 轉換音檔 ----------------
def _wav16k(path, seconds=1.0, amp=0.4):
    import wave
    t = np.arange(int(seconds * 16000)) / 16000
    pcm = (amp * np.sin(2 * np.pi * 220 * t) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())
    return path


def _read_wav(path):
    import wave
    with wave.open(str(path), "rb") as w:
        return w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), "<i2")


def test_rvc_server_convert_file(tmp_path):
    engine = rvc_server.Engine(str(tmp_path), rvc_module=fake_rvc.module, config=fake_rvc.config,
                               offline=fake_rvc.offline)
    with pytest.raises(RuntimeError, match="還沒載入"):
        engine.convert({"src": "x", "dst": "y"})
    pth = tmp_path / "m.pth"
    pth.write_bytes(b"x")
    engine.load({"pth": str(pth), "pitch": 12, "f0method": "fcpe", "block_time": 0.2})
    info = engine.convert({"src": str(_wav16k(tmp_path / "in.wav", 2.0)), "dst": str(tmp_path / "out.wav")})
    sr, pcm = _read_wav(tmp_path / "out.wav")
    assert sr == 40000 and info["sr"] == 40000 and abs(len(pcm) - 80000) < 400 and info["seconds"] == 2.0
    args = fake_rvc.Pipeline.last_args
    assert args["pitch"] == 12 and args["f0_method"] == "rmvpe", "fcpe 整段推論不一定有，改用 rmvpe"
    assert args["index"] == "" and args["index_rate"] == 0, "沒有索引就不能叫它用"
    assert np.abs(pcm).max() > 8000, "聲音不能不見"
    # 即時變聲的狀態不能被轉換弄亂
    out = engine.process(np.zeros(engine.block16, np.float32))
    assert len(out) == engine.block_frame
    # 壞檔案：給使用者看得懂的錯誤
    with pytest.raises(ValueError, match="沒有聲音"):
        engine.convert({"src": str(_wav16k(tmp_path / "quiet.wav", 2.0, amp=0)), "dst": str(tmp_path / "o2.wav")})
    (tmp_path / "bad.mp3").write_bytes(b"not audio")
    with pytest.raises(ValueError, match="讀不了"):
        engine.convert({"src": str(tmp_path / "bad.mp3"), "dst": str(tmp_path / "o3.wav")})


def _draft(client, ctrl, items, **prep):
    """新增音效的草稿：送出要轉的聲音版本，等全部轉完。"""
    r = client.post("/api/draft", json={**prep, "items": items})
    assert r.json()["ok"], r.text
    assert wait_for(lambda: not ctrl.snapshot()["draft"]["busy"], 30) and ctrl.wait_idle(20)
    return ctrl.snapshot()["draft"]


def test_web_convert_file(voice_dir, tmp_path, tts_url, rvc_port, monkeypatch):
    """上傳音檔 → 草稿用目前的聲音轉 → 加入音效板；轉完即時變聲照常。"""
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="bob")
    monkeypatch.chdir(tmp_path)          # 跟 main.py 一樣用相對路徑的 data 資料夾
    client = TestClient(create_app(ctrl, EventHub(), data_dir="data"))
    wav = _wav16k(tmp_path / "src.wav", 1.5).read_bytes()
    assert client.get("/api/sounds/nope/file").status_code == 404
    assert client.post("/api/convert?name=x.wav", content=wav).status_code in (404, 405), "舊的一步轉換 API 拿掉了"

    ctrl.set_mode("rvc")
    assert ctrl.wait_idle() and ctrl.backends["rvc"] == "ready"
    ctrl.voices.current.rvc["pitch"] = 5
    ctrl.rvc.set_params(pitch=5)
    assert client.post("/api/convert/upload?name=歌.wav", content=wav).json()["ok"]
    d = _draft(client, ctrl, [{"voice": "bob"}])
    assert d["items"][0]["state"] == "done", d
    assert fake_rvc.Pipeline.last_args["pitch"] == 5, "沒給音高＝用介面上調的音高"
    assert Path(fake_rvc.Pipeline.last_args["src"]).is_absolute(), "RVC 伺服器的工作目錄不在本專案，路徑一定要絕對"
    assert fake_rvc.Pipeline.last_args["index"].endswith("added_IVF.index")
    assert client.post("/api/draft/commit", json={}).json()["ok"]

    sounds = client.get("/api/state").json()["sounds"]
    assert len(sounds) == 1 and sounds[0]["name"] == "歌" and sounds[0]["voice"] == "Bob" and sounds[0]["pitch"] == 5
    assert not any((tmp_path / "data" / "convert").glob("*")), "上傳的暫存檔要清掉"
    assert not (tmp_path / "sounds" / "_draft").exists(), "草稿資料夾要清掉"
    sid = sounds[0]["id"]
    r = client.get(f"/api/sounds/{sid}/file")
    assert r.status_code == 200 and r.content[:4] == b"RIFF" and "attachment" not in r.headers.get("content-disposition", "")
    r = client.get(f"/api/sounds/{sid}/file?download=true")
    assert "attachment" in r.headers["content-disposition"] and "Bob.wav" in r.headers["content-disposition"]

    # 轉換完即時變聲照常
    player.chunks.clear()
    for f in sine_frames(1.0):
        ctrl.feed(f)
    assert wait_for(lambda: len(player.audio()) > 0), "轉換後即時變聲要恢復"

    # 壞檔案：那個版本失敗，原因寫清楚，不留類別名稱
    assert client.post("/api/convert/upload?name=x.mp3", content=b"garbage").json()["ok"]
    d = _draft(client, ctrl, [{"voice": "bob"}])
    it = d["items"][0]
    assert it["state"] == "fail" and it["text"].startswith("讀不了"), it
    assert client.post("/api/convert/discard").json()["ok"]
    assert client.post("/api/convert/upload?name=x.wav", content=b"").status_code == 400


def test_reconvert_version_uses_its_own_voice(voice_dir, tmp_path, tts_url, rvc_port, monkeypatch):
    """重轉某個版本：用指定的聲音轉（不一定是目前選的），做完換回目前的聲音；換掉原本那個版本，不是多一個。"""
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="bob")
    monkeypatch.chdir(tmp_path)
    client = TestClient(create_app(ctrl, EventHub(), data_dir="data"))
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle()
    assert client.post("/api/convert/upload?name=嗨.wav", content=_wav16k(tmp_path / "s.wav", 1.0).read_bytes()).json()["ok"]
    _draft(client, ctrl, [{"voice": "bob"}])
    assert client.post("/api/draft/commit", json={}).json()["ok"]
    d = client.get("/api/state").json()["sounds"][0]
    assert d["pitch"] == 0 and d["repitch"] and d["voice"] == "Bob" and "src" not in d
    sid = d["id"]
    assert (tmp_path / "sounds" / f"{sid}.src.wav").is_file(), "原始音檔要留在音效板資料夾"

    # 換成 carol 之後重轉 bob 的版本：用 bob 轉，做完換回 carol
    ctrl.select_voice("carol")
    assert ctrl.wait_idle() and ctrl.rvc.loaded_key == "carol"
    assert client.post(f"/api/sounds/{sid}/draft", json={"vid": ""}).json()["ok"]
    _draft(client, ctrl, [{"voice": "bob", "pitch": -7}])
    assert fake_rvc.Pipeline.last_args["pitch"] == -7
    assert fake_rvc.Pipeline.last_args["index"].endswith("added_IVF.index"), "要用 bob 的模型（有索引），不是 carol"
    assert ctrl.rvc.loaded_key == "carol" and ctrl.backends["rvc"] == "ready", "做完要換回目前的聲音"
    assert client.post("/api/draft/commit", json={}).json()["replace"]
    st = ctrl.snapshot()
    assert [x["pitch"] for x in st["sounds"]] == [-7] and len(st["sounds"][0]["versions"]) == 1, "換掉原本那個版本"
    assert ctrl.voices.voices["bob"].rvc["pitch"] == 0, "不能動到即時變聲的音高"

    # 語音克隆模式也能轉；音高超過範圍夾到 ±24；換成 carol
    ctrl.set_mode("clone")
    assert ctrl.wait_idle()
    assert client.post(f"/api/sounds/{sid}/draft", json={"vid": ""}).json()["ok"]
    _draft(client, ctrl, [{"voice": "carol", "pitch": 30}])
    assert not fake_rvc.Pipeline.last_args["index"], "要用 carol 的模型（沒有索引）"
    assert client.post("/api/draft/commit", json={}).json()["replace"]
    d = ctrl.snapshot()["sounds"][0]
    assert (d["voice"], d["voice_key"], d["pitch"]) == ("Carol", "carol", 24) and ctrl.mode == "clone"

    # 沒有原始音檔的不能重轉
    ctrl.sounds.get(sid).pop("src")
    r = client.post(f"/api/sounds/{sid}/draft", json={"vid": ""})
    assert r.status_code == 400 and "原始音檔" in r.json()["error"]
    assert ctrl.snapshot()["sounds"][0]["repitch"] is False


# ---------------- 快捷鍵（介面上修改、自動配） ----------------
def test_hotkeys_assign_edit_and_remember(voice_dir, tmp_path, tts_url, rvc_port):
    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.prefs_path = tmp_path / "prefs.json"
    calls = []
    ctrl.on_hotkeys_changed = lambda: calls.append(1)

    # 啟動時沒有快捷鍵的聲音自動往後配（alice 已經是 F1）
    assert sorted(ctrl.assign_hotkeys()) == ["bob", "carol"]
    hk = {v["key"]: v["hotkey"] for v in ctrl.snapshot()["voices"]}
    assert hk == {"alice": "f1", "bob": "f2", "carol": "f3"}
    assert ctrl.snapshot()["hotkeys"]["ptt_key"] == "caps lock"

    # 改聲音的鍵；撞到別人或全域的要擋下並說是誰
    ctrl.set_hotkey("voice:bob", "Ctrl+F5")
    assert ctrl.voices.voices["bob"].hotkey == "ctrl+f5" and calls
    with pytest.raises(ValueError, match="Alice"):
        ctrl.set_hotkey("voice:carol", "f1")
    with pytest.raises(ValueError, match="切換模式"):
        ctrl.set_hotkey("voice:carol", "f10")
    with pytest.raises(ValueError, match="不能當快捷鍵"):
        ctrl.set_hotkey("voice:carol", "ctrl+notakey")
    with pytest.raises(ValueError, match="按住說話"):
        ctrl.set_hotkey("global:ptt_key", "")
    ctrl.set_hotkey("voice:carol", "")                          # 清掉
    assert ctrl.voices.voices["carol"].hotkey is None

    # 改全域的，存在 prefs.json；空出來的 F10 可以給聲音
    ctrl.set_hotkey("global:toggle_mode", "ctrl+m")
    ctrl.set_hotkey("global:ptt_key", "right ctrl")
    assert ctrl.cfg.segmenter.ptt_key == "right ctrl"
    ctrl.set_hotkey("voice:carol", "f10")

    ctrl2, _, _ = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl2.prefs_path = ctrl.prefs_path
    ctrl2.load_prefs()
    assert ctrl2.cfg.hotkeys.toggle_mode == "ctrl+m" and ctrl2.cfg.segmenter.ptt_key == "right ctrl"
    assert ctrl2.voices.voices["carol"].hotkey == "f10"         # overrides.json
    assert ctrl2.assign_hotkeys() == []


def test_hotkey_api_and_pause(voice_dir, tmp_path, tts_url, rvc_port):
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    client = TestClient(create_app(ctrl, EventHub()))
    assert client.post("/api/hotkey", json={"target": "voice:bob", "key": "f7"}).json()["ok"]
    assert ctrl.voices.voices["bob"].hotkey == "f7"
    r = client.post("/api/hotkey", json={"target": "voice:carol", "key": "f7"})
    assert r.status_code == 400 and "Bob" in r.json()["error"]
    assert not ctrl.hotkeys_paused
    assert client.post("/api/hotkey/pause", json={"on": True}).json()["ok"] and ctrl.hotkeys_paused
    assert client.post("/api/hotkey/pause", json={"on": False}).json()["ok"] and not ctrl.hotkeys_paused


def test_hotkeys_enable_disable_all(voice_dir, tmp_path, tts_url, rvc_port):
    import main
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app

    class FakeKB:
        def __init__(self):
            self.keys = {}
            self.removed = []
            self.pressed = False

        def add_hotkey(self, key, fn, args=()):
            self.keys[key] = (fn, args)
            return key

        def remove_hotkey(self, h):
            self.removed.append(h)
            self.keys.pop(h, None)

        def is_pressed(self, _key):
            return self.pressed

    ctrl, _, _ = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl.prefs_path = tmp_path / "prefs.json"
    kb = FakeKB()
    hk = main.Hotkeys(ctrl, ctrl.cfg.hotkeys)
    hk.kb = kb
    hk.register_all()
    ctrl.on_hotkeys_changed = hk.register_all
    ctrl.segmenter._keyboard = kb
    client = TestClient(create_app(ctrl, EventHub()))

    assert ctrl.snapshot()["settings"]["hotkeys_enabled"] is True
    assert kb.keys and hk.handles
    saved_fn, saved_args = kb.keys[ctrl.cfg.hotkeys.next_voice]
    kb.pressed = True
    assert ctrl.segmenter._key_pressed() is True

    # 停用全部快捷鍵：移除註冊、按住說話鍵失效、介面按鈕仍有效、callback 也不執行
    assert client.post("/api/settings", json={"hotkeys_enabled": False}).json()["ok"]
    assert ctrl.snapshot()["settings"]["hotkeys_enabled"] is False
    assert hk.handles == [] and kb.keys == {} and kb.removed
    assert ctrl.segmenter._key_pressed() is False
    ctrl.segmenter.ui_pressed.set()
    assert ctrl.segmenter._key_pressed() is True
    ctrl.segmenter.ui_pressed.clear()
    before_voice = ctrl.voices.current_key
    saved_fn(*saved_args)
    assert ctrl.voices.current_key == before_voice

    # 停用中錄新鍵結束或改鍵，不會自己恢復啟用
    assert client.post("/api/hotkey/pause", json={"on": True}).json()["ok"]
    assert client.post("/api/hotkey/pause", json={"on": False}).json()["ok"]
    assert client.post("/api/hotkey", json={"target": "voice:bob", "key": "f7"}).json()["ok"]
    assert ctrl.hotkeys_enabled is False and kb.keys == {}

    # 記住在 prefs.json，重開後維持停用
    ctrl2, _, _ = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    ctrl2.prefs_path = tmp_path / "prefs.json"
    ctrl2.load_prefs()
    assert ctrl2.hotkeys_enabled is False and ctrl2.segmenter.hotkeys_enabled is False

    # 重新開啟：全部重新註冊（含剛改的 F7），按住說話鍵恢復
    assert client.post("/api/settings", json={"hotkeys_enabled": True}).json()["ok"]
    assert ctrl.snapshot()["settings"]["hotkeys_enabled"] is True
    assert "f7" in kb.keys and ctrl.cfg.hotkeys.next_voice in kb.keys
    assert ctrl.segmenter._key_pressed() is True


# ---------------- 只有即時變聲的版本 ----------------
def test_clone_installed_detection(tmp_path):
    from app.engines import clone_installed
    cfg = Config()
    cfg.engines.gpt_sovits_dir = str(tmp_path / "gpt-sovits")
    assert not clone_installed(cfg)                      # 只有即時變聲的打包版：沒有這個資料夾
    (tmp_path / "gpt-sovits" / "runtime").mkdir(parents=True)
    assert not clone_installed(cfg)                      # 資料夾在但沒有 python.exe（沒解壓完整）也不算
    (tmp_path / "gpt-sovits" / "runtime" / "python.exe").write_bytes(b"")
    assert clone_installed(cfg)                          # 之後複製進來，重開就有語音克隆
    cfg.engines.autostart = False
    cfg.engines.gpt_sovits_dir = str(tmp_path / "nope")
    assert clone_installed(cfg)                          # 自己開 .bat 的開發環境不判斷


def test_rvc_only_edition(voice_dir, tmp_path, tts_url, rvc_port):
    from fastapi.testclient import TestClient

    from app.controller import NO_CLONE
    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="carol")
    ctrl.clone_available = False
    ctrl.set_mode("rvc")
    assert ctrl.wait_idle() and ctrl.backends["rvc"] == "ready"
    assert ctrl.snapshot()["clone_available"] is False

    with pytest.raises(ValueError, match=NO_CLONE):
        ctrl.set_mode("clone")
    with pytest.raises(ValueError, match=NO_CLONE):
        ctrl.toggle_mode()                               # 快捷鍵按到也不會切過去
    with pytest.raises(ValueError, match=NO_CLONE):
        ctrl.preview("哈囉")
    assert ctrl.mode == "rvc" and ctrl.pipeline is None and ctrl.backends["stt"] == "unloaded"

    client = TestClient(create_app(ctrl, EventHub()))
    r = client.post("/api/mode", json={"mode": "clone"})
    assert r.status_code == 400 and NO_CLONE in r.json()["error"]
    assert client.get("/api/state").json()["clone_available"] is False
    # 即時變聲照常
    assert client.post("/api/voice", json={"key": "bob"}).json()["ok"]
    assert ctrl.wait_idle() and ctrl.rvc.loaded_key == "bob" and ctrl.backends["rvc"] == "ready"


def test_rvc_only_hotkeys_skip_clone_keys(voice_dir, tmp_path, tts_url, rvc_port):
    import main

    class FakeKB:
        def __init__(self):
            self.keys = []

        def add_hotkey(self, key, fn, args=()):
            self.keys.append(key)
            return key

        def remove_hotkey(self, h):
            pass

    ctrl, _, _ = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    hk = main.Hotkeys(ctrl, ctrl.cfg.hotkeys)
    hk.kb = FakeKB()
    hk.register_all()
    c = ctrl.cfg.hotkeys
    assert c.toggle_mode in hk.kb.keys and c.toggle_rewrite in hk.kb.keys
    ctrl.clone_available = False
    hk.kb = FakeKB()
    hk.register_all()
    assert c.toggle_mode not in hk.kb.keys and c.toggle_rewrite not in hk.kb.keys
    assert c.next_voice in hk.kb.keys and c.cancel in hk.kb.keys


def test_rename_voice_updates_sounds_hotkeys_and_rvc(voice_dir, tmp_path, tts_url, rvc_port):
    from fastapi.testclient import TestClient

    from app.sounds import write_wav
    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port, default="bob")
    registered = []
    ctrl.on_voices_changed = lambda: registered.append(list(ctrl.voices.voices))
    wav = tmp_path / "a.wav"
    write_wav(wav, 16000, np.zeros(1600, np.float32) + 0.1)
    s = ctrl.sounds.add(wav, "笑", "Bob", voice_key="bob", pitch=0)
    ctrl.rvc.loaded_key = "bob"
    client = TestClient(create_app(ctrl, EventHub(), data_dir=tmp_path / "data"))

    r = client.post("/api/voices/bob/rename", json={"name": "小明"})
    assert r.json() == {"ok": True, "key": "小明"}
    assert ctrl.voices.current_key == "小明" and ctrl.rvc.loaded_key == "小明"       # 模型沒變，不用重新載入
    assert ctrl.sounds.get(s["id"])["voice_key"] == "小明" and ctrl.sounds.get(s["id"])["voice"] == "小明"
    assert registered and "小明" in registered[-1]
    assert any("Bob 改名為 小明" in e.get("text", "") for e in events)

    assert client.post("/api/voices/小明/rename", json={"name": "alice"}).status_code == 409
    assert client.post("/api/voices/小明/rename", json={"name": "a/b"}).status_code == 400
    assert client.post("/api/voices/nobody/rename", json={"name": "x"}).status_code == 404
