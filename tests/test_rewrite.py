"""AI 整理句子：打開前確認 Ollama、連不上自動關掉。用假的 Ollama（OpenAI 相容 API）。"""
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import fake_tts_server  # noqa: E402
from app.config import Config, RewriteCfg  # noqa: E402
from app.rewrite import NEED_OLLAMA, Rewriter, system_prompt  # noqa: E402
from test_core import FakePlayer, FakeSTT  # noqa: E402


class FakeOllama(BaseHTTPRequestHandler):
    models = ["qwen2.5:7b-instruct"]
    chats: list = []

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/models":
            self._send(200, {"object": "list", "data": [{"id": m} for m in self.models]})
        else:
            self._send(404, {})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeOllama.chats.append(req)
        if req["model"] not in self.models:
            self._send(404, {"error": "model not found"})
            return
        text = req["messages"][-1]["content"].replace("嗯", "").replace("那個", "")
        self._send(200, {"choices": [{"message": {"role": "assistant", "content": text}}]})


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture()
def ollama():
    FakeOllama.models = ["qwen2.5:7b-instruct"]
    FakeOllama.chats = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()
    srv.server_close()


@pytest.fixture()
def fast_check(monkeypatch):
    monkeypatch.setattr(Rewriter, "CHECK_TIMEOUT_S", 0.5)
    monkeypatch.setattr(Rewriter, "WARMUP_TIMEOUT_S", 0.5)


def test_prompt_follows_language():
    assert "台灣繁體" in system_prompt("zh")
    assert "不要翻譯" in system_prompt("ja") and "日文" in system_prompt("ja")
    assert "不要翻譯" in system_prompt("auto")


def test_check_ok_and_rewrite(ollama):
    _, url = ollama
    r = Rewriter(RewriteCfg(base_url=url))
    assert r.check() is None
    assert FakeOllama.chats, "確認時要先呼叫一次讓 Ollama 把模型載入"
    assert r.rewrite("嗯那個今天要不要打牌", "zh") == "今天要不要打牌"
    assert FakeOllama.chats[-1]["messages"][0]["content"] == system_prompt("zh")


def test_check_model_missing(ollama):
    _, url = ollama
    FakeOllama.models = ["llama3:8b"]
    err = Rewriter(RewriteCfg(base_url=url)).check()
    assert "qwen2.5:7b-instruct" in err and "ollama pull" in err
    assert not FakeOllama.chats


def test_check_unreachable(fast_check):
    r = Rewriter(RewriteCfg(base_url=f"http://127.0.0.1:{free_port()}/v1"))
    assert r.check() == NEED_OLLAMA
    assert r.rewrite("你好") is None and r.down


def make_ctrl(tmp_path, url, enabled=False):
    from app.controller import Controller
    from app.rvc_client import RVCClient
    from app.tts_client import TTSClient
    from app.voices import VoiceBank
    cfg = Config()
    cfg.rewrite.base_url = url
    cfg.rewrite.enabled = enabled
    cfg.pipeline.log_dir = str(tmp_path / "logs")
    (tmp_path / "voices").mkdir()
    bank = VoiceBank(tmp_path / "voices", "alice", overrides_path=tmp_path / "ov.json")
    events = []
    ctrl = Controller(cfg, bank, FakePlayer(), stt_factory=FakeSTT, tts=TTSClient(cfg.tts),
                      rvc_factory=lambda **kw: RVCClient(cfg.rvc, **kw),
                      rewriter=Rewriter(cfg.rewrite), emit=events.append)
    return ctrl, events


def wait_for(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_controller_turns_on_when_ollama_ok(tmp_path, ollama):
    ctrl, events = make_ctrl(tmp_path, ollama[1])
    try:
        ctrl.update_settings({"rewrite": True})
        assert wait_for(lambda: not ctrl.rewrite_checking)
        s = ctrl.snapshot()["settings"]
        assert s["rewrite"] is True and s["rewrite_error"] == ""
        ctrl.toggle_rewrite()
        assert ctrl.snapshot()["settings"]["rewrite"] is False
    finally:
        ctrl.rvc.close()


def test_controller_stays_off_without_ollama(tmp_path, fast_check):
    ctrl, events = make_ctrl(tmp_path, f"http://127.0.0.1:{free_port()}/v1")
    try:
        ctrl.update_settings({"rewrite": True})
        assert ctrl.snapshot()["settings"]["rewrite_checking"] is True
        assert wait_for(lambda: not ctrl.rewrite_checking)
        s = ctrl.snapshot()["settings"]
        assert s["rewrite"] is False and s["rewrite_error"] == NEED_OLLAMA
        assert not ctrl.cfg.rewrite.enabled
        assert any(e.get("kind") == "error" and e.get("text") == NEED_OLLAMA for e in events)
    finally:
        ctrl.rvc.close()


def test_controller_checks_on_startup_when_config_enabled(tmp_path, fast_check):
    ctrl, _ = make_ctrl(tmp_path, f"http://127.0.0.1:{free_port()}/v1", enabled=True)
    try:
        assert wait_for(lambda: not ctrl.rewrite_checking)
        assert ctrl.snapshot()["settings"]["rewrite"] is False
        assert ctrl.rewrite_error == NEED_OLLAMA
    finally:
        ctrl.rvc.close()


class DownRewriter:
    down = False

    def rewrite(self, text, lang):
        self.down = True     # 像 Ollama 中途被關掉
        return None


def test_pipeline_turns_off_when_ollama_goes_away(tmp_path):
    from app.pipeline import Pipeline
    from app.segmenter import Utterance
    from app.tts_client import TTSClient
    from app.voices import VoiceBank

    srv, url = fake_tts_server.start()
    try:
        d = tmp_path / "voices" / "alice"
        d.mkdir(parents=True)
        (d / "ref.wav").write_bytes(fake_tts_server.wav_header(data_size=0))
        (d / "ref.txt").write_text("你好我是測試", encoding="utf-8")
        cfg = Config()
        cfg.tts.base_url = url
        cfg.rewrite.enabled = True
        cfg.pipeline.log_dir = str(tmp_path / "logs")
        bank = VoiceBank(tmp_path / "voices", "alice")
        tts = TTSClient(cfg.tts)
        tts.set_voice(bank.current)
        events = []
        pipe = Pipeline(FakeSTT(), tts, FakePlayer(), bank, cfg, DownRewriter(), emit=events.append)
        pipe.start()
        now = time.perf_counter()
        pipe.submit(Utterance(audio=np.ones(16000, np.float32) * 0.1, t_start=now, t_end=now))
        assert wait_for(lambda: any(e.get("type") == "rewrite_down" for e in events))
        assert pipe.rewrite_enabled is False
        assert wait_for(lambda: (tmp_path / "logs" / "latency.csv").exists())   # 這句照樣用原句唸出來
    finally:
        srv.shutdown()
