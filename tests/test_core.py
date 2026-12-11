"""不需要 GPU / 麥克風的測試：wav 串流解析、TTS 用戶端、聲音庫、pipeline 串接。"""
import queue
import struct
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import fake_tts_server  # noqa: E402
from app.config import Config, TTSCfg  # noqa: E402
from app.tts_client import TTSClient, WavStreamParser  # noqa: E402
from app.voices import VoiceBank  # noqa: E402


@pytest.fixture(scope="module")
def server():
    srv, url = fake_tts_server.start()
    yield url
    srv.shutdown()


@pytest.fixture()
def voice_dir(tmp_path):
    for key, extra in [("alice", {}), ("bob", {"gpt.ckpt": b"x", "sovits.pth": b"x"})]:
        d = tmp_path / key
        d.mkdir()
        (d / "ref.wav").write_bytes(fake_tts_server.wav_header(data_size=0))
        (d / "ref.txt").write_text("你好我是測試", encoding="utf-8")
        (d / "voice.yaml").write_text(f"name: {key.upper()}\nhotkey: f1\n", encoding="utf-8")
        for name, data in extra.items():
            (d / name).write_bytes(data)
    (tmp_path / "broken").mkdir()  # 沒有任何素材，應該被略過
    return tmp_path


# ---------- WavStreamParser ----------
def test_parser_byte_by_byte_matches_whole():
    pcm = (np.linspace(-1, 1, 1000) * 32000).astype("<i2")
    data = fake_tts_server.wav_header(sr=24000) + pcm.tobytes()
    p = WavStreamParser()
    out = [x for b in data if (x := p.feed(bytes([b]))) is not None]
    got = np.concatenate(out)
    assert p.sample_rate == 24000
    assert np.allclose(got, pcm.astype(np.float32) / 32768)


def test_parser_skips_extra_chunks_and_stereo():
    fmt = struct.pack("<IHHIIHH", 16, 1, 2, 48000, 48000 * 4, 4, 16)
    lst = b"LIST" + struct.pack("<I", 5) + b"abcde" + b"\x00"  # 奇數長度要補齊
    stereo = np.array([[1000, 3000], [-2000, 0]], dtype="<i2")
    data = b"RIFF" + struct.pack("<I", 0) + b"WAVE" + b"fmt " + fmt + lst + b"data" + struct.pack("<I", 8) + stereo.tobytes()
    p = WavStreamParser()
    got = p.feed(data)
    assert p.sample_rate == 48000 and p.channels == 2
    assert np.allclose(got, np.array([2000, -1000], np.float32) / 32768)


def test_parser_rejects_non_wav():
    with pytest.raises(ValueError):
        WavStreamParser().feed(b"OggS" + b"\x00" * 20)


# ---------- TTSClient ----------
def test_tts_stream_and_request(server, voice_dir):
    bank = VoiceBank(voice_dir, "alice")
    assert set(bank.voices) == {"alice", "bob"}
    c = TTSClient(TTSCfg(base_url=server, streaming_mode=3))
    c.set_voice(bank.current)
    chunks = list(c.stream("你好"))
    assert len(chunks) >= 3, "應該是邊收邊吐，不是一次給完"
    sr = chunks[0][0]
    total = sum(len(p) for _, p in chunks)
    assert sr == 32000 and total == 16000
    req = fake_tts_server.Handler.requests[-1]
    assert req["streaming_mode"] == 3 and req["media_type"] == "wav"
    assert Path(req["ref_audio_path"]).is_absolute()
    assert req["prompt_text"] == "你好我是測試"


def test_tts_cancel_stops_early(server, voice_dir):
    c = TTSClient(TTSCfg(base_url=server))
    c.set_voice(VoiceBank(voice_dir, "alice").current)
    cancel = threading.Event()
    got = 0
    for _ in c.stream("你好", cancel):
        got += 1
        cancel.set()
    assert got == 1


def test_tts_error_message(server, voice_dir):
    c = TTSClient(TTSCfg(base_url=server))
    c.set_voice(VoiceBank(voice_dir, "alice").current)
    with pytest.raises(RuntimeError, match="400"):
        list(c.stream("ERROR"))


def test_weight_switching_only_when_needed(server, voice_dir):
    fake_tts_server.Handler.weights.clear()
    bank = VoiceBank(voice_dir, "alice")
    c = TTSClient(TTSCfg(base_url=server, base_gpt_weights="base.ckpt", base_sovits_weights="base.pth"))
    c.set_voice(bank.select("alice"))   # 底模
    c.set_voice(bank.select("alice"))   # 一樣，不該再呼叫
    c.set_voice(bank.select("bob"))     # 專屬權重
    c.set_voice(bank.select("alice"))   # 換回底模
    w = fake_tts_server.Handler.weights
    assert len(w) == 6
    assert "bob" in w[2] and "bob" in w[3] and "base" in w[4]


def test_voicebank_next_cycles(voice_dir):
    bank = VoiceBank(voice_dir, "alice")
    assert bank.next().key == "bob"
    assert bank.next().key == "alice"


# ---------- Pipeline（STT / Player 用假的）----------
class FakeSTT:
    def transcribe(self, audio):
        return None if audio.max() == 0 else "今天晚上要不要打牌"


class FakePlayer:
    is_playing = False

    def __init__(self):
        self.pushed = []
        self.cleared = 0

    def push(self, sr, pcm):
        self.pushed.append((sr, len(pcm)))

    def clear(self):
        self.cleared += 1


class FakeRewriter:
    def rewrite(self, text, lang):
        return text + "啦"


def test_pipeline_end_to_end(server, voice_dir, tmp_path):
    from app.pipeline import Pipeline
    from app.segmenter import Utterance

    cfg = Config()
    cfg.tts.base_url = server
    cfg.rewrite.enabled = True
    cfg.pipeline.log_dir = str(tmp_path / "logs")
    bank = VoiceBank(voice_dir, "alice")
    tts = TTSClient(cfg.tts)
    tts.set_voice(bank.current)
    player = FakePlayer()
    pipe = Pipeline(FakeSTT(), tts, player, bank, cfg, FakeRewriter())
    pipe.start()

    now = time.perf_counter()
    pipe.submit(Utterance(audio=np.zeros(16000, np.float32), t_start=now, t_end=now))       # 靜音：略過
    pipe.submit(Utterance(audio=np.ones(16000, np.float32) * 0.1, t_start=now, t_end=now))
    deadline = time.time() + 5
    while time.time() < deadline and not (tmp_path / "logs" / "latency.csv").exists():
        time.sleep(0.05)
    log = (tmp_path / "logs" / "latency.csv").read_text(encoding="utf-8")
    assert "今天晚上要不要打牌啦" in log            # 有整理句子、有轉簡體（這句繁簡相同）
    assert sum(n for _, n in player.pushed) == 16000
    req = fake_tts_server.Handler.requests[-1]
    assert req["text"] == "今天晚上要不要打牌啦"

    # 切換聲音交給 TTS 執行緒，在下一句生效
    pipe.switch_voice("bob")
    pipe.submit(Utterance(audio=np.ones(16000, np.float32) * 0.1, t_start=now, t_end=now))
    deadline = time.time() + 5
    while time.time() < deadline and "bob" not in str(tts.voice.key):
        time.sleep(0.05)
    assert tts.voice.key == "bob"

    pipe.cancel_current()
    assert player.cleared == 1


def test_traditional_converted_to_simplified(server, voice_dir, tmp_path):
    from app.pipeline import Pipeline
    from app.segmenter import Utterance

    class TradSTT:
        def transcribe(self, audio):
            return "這個遊戲真的很難"

    cfg = Config()
    cfg.tts.base_url = server
    cfg.pipeline.log_dir = str(tmp_path / "logs")
    bank = VoiceBank(voice_dir, "alice")
    tts = TTSClient(cfg.tts)
    tts.set_voice(bank.current)
    pipe = Pipeline(TradSTT(), tts, FakePlayer(), bank, cfg)
    pipe.start()
    n = len(fake_tts_server.Handler.requests)
    now = time.perf_counter()
    pipe.submit(Utterance(audio=np.ones(8000, np.float32), t_start=now, t_end=now))
    deadline = time.time() + 5
    while time.time() < deadline and len(fake_tts_server.Handler.requests) == n:
        time.sleep(0.05)
    assert fake_tts_server.Handler.requests[-1]["text"] == "这个游戏真的很难"


def test_bounded_queue_drops_oldest():
    from app.pipeline import Pipeline

    cfg = Config()
    cfg.pipeline.max_pending = 2
    pipe = Pipeline.__new__(Pipeline)
    pipe.cfg = cfg
    pipe.emit = lambda ev: None
    q = queue.Queue()
    for i in range(5):
        pipe._put_bounded(q, i)
    assert [q.get_nowait() for _ in range(q.qsize())] == [3, 4]


def test_resample_length():
    from app.player import resample
    out = resample(np.zeros(32000, np.float32), 32000, 48000)
    assert len(out) == 48000 and out.dtype == np.float32


def test_config_yaml_loads():
    cfg = Config.load(ROOT / "config.yaml")
    assert cfg.tts.streaming_mode == 3 and cfg.segmenter.mode == "ptt"


# ---------- Segmenter（VAD 邏輯，用假的語音機率）----------
def test_vad_segments_one_utterance():
    from app.audio_io import FRAME_SAMPLES
    from app.config import SegmenterCfg
    from app.segmenter import Segmenter

    frames = queue.Queue()
    got = []
    seg = Segmenter(SegmenterCfg(mode="vad", vad_silence_ms=200, min_utterance_s=0.3),
                    frames, queue.Queue(), on_utterance=got.append)

    class FakeVad:
        def reset_states(self):
            pass
    seg._vad = FakeVad()
    seg._speech_prob = lambda f: float(f[0])          # 每塊第一個取樣就是「語音機率」
    pattern = [0.0] * 10 + [0.9] * 20 + [0.0] * 15   # 靜音 → 0.64 秒講話 → 靜音
    for p in pattern:
        frames.put(np.full(FRAME_SAMPLES, p, np.float32))
    threading.Thread(target=seg._run_vad, daemon=True).start()
    deadline = time.time() + 3
    while time.time() < deadline and not got:
        time.sleep(0.02)
    seg.stop()
    assert len(got) == 1
    voiced = int((got[0].audio > 0.5).sum() / FRAME_SAMPLES)
    assert voiced == 20                               # 講話的每一塊都在
    assert got[0].duration < (20 + 7 + 3) * FRAME_SAMPLES / 16000  # 尾巴靜音有修掉


# ---------- Player 緩衝 callback ----------
def test_sink_callback_drains_in_order():
    from app.player import _Sink
    import collections

    s = _Sink.__new__(_Sink)
    s._buf, s._lock, s.volume = collections.deque(), threading.Lock(), 1.0
    s.push(np.arange(5, dtype=np.float32) / 10)
    s.push(np.arange(5, 8, dtype=np.float32) / 10)
    out = np.zeros((6, 2), np.float32)
    s._callback(out, 6, None, None)
    assert np.allclose(out[:, 0], np.arange(6) / 10) and np.allclose(out[:, 1], out[:, 0])
    out2 = np.zeros((4, 2), np.float32)
    s._callback(out2, 4, None, None)
    assert np.allclose(out2[:, 0], [0.6, 0.7, 0, 0])    # 不夠就補靜音
    assert s.pending_samples == 0


def test_soft_limit_never_clips_and_leaves_quiet_audio_alone():
    from app.player import LIMIT_CEIL, soft_limit
    quiet = np.linspace(-0.6, 0.6, 1000, dtype=np.float32)
    assert np.array_equal(soft_limit(quiet), quiet)                   # 正常音量完全不動
    loud = np.sin(np.linspace(0, 40, 4800)).astype(np.float32) * 1.8  # 放大到會削頂的程度
    y = soft_limit(loud)
    assert np.abs(y).max() <= LIMIT_CEIL + 1e-6
    assert np.all(np.diff(np.sign(y)) == np.diff(np.sign(loud)))     # 波形形狀（正負）不變
    assert np.abs(np.diff(y)).max() <= np.abs(np.diff(loud)).max()   # 沒有硬截斷造成的跳變


def test_player_without_any_output_device():
    """電腦完全沒有播放裝置：用不出聲的替身，程式照樣開、之後還能換成真的裝置。"""
    from app.player import Player

    p = Player("auto", None, silent=True)
    p.start()
    p.push(32000, np.ones(320, np.float32))
    p.trim(0.1)
    p.clear()
    assert p.main.name == "" and p.output_choice == "auto" and p.output_sr == 48000


def test_capture_set_device_without_mic(monkeypatch):
    """啟動時沒有麥克風（從沒開成功）：換裝置失敗時不要再去開原本那個，直接回報這次的錯誤。"""
    from app import audio_io

    cap = audio_io.AudioCapture(None)
    calls = []

    def boom(self):
        calls.append(1)
        raise RuntimeError("no device")

    monkeypatch.setattr(audio_io.AudioCapture, "start", boom)
    monkeypatch.setattr(audio_io, "find_device", lambda c, kind: 3)
    with pytest.raises(RuntimeError, match="no device"):
        cap.set_device("USB Mic")
    assert calls == [1] and cap.choice is None and cap.device is None
