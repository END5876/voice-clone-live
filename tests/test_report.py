"""回報問題：打包紀錄、設定、電腦資訊；不放聲音檔；只留最近幾個；網頁 API 打開檔案總管。"""
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from app import report  # noqa: E402
from test_modes import make_ctrl, rvc_port, tts_url, voice_dir, _close_rvc  # noqa: E402,F401


def _fake_root(root: Path):
    (root / "logs").mkdir(parents=True)
    (root / "logs" / "app.log").write_text("[聲音] 共 2 位\nTraceback: boom\n", encoding="utf-8")
    (root / "logs" / "rvc.log").write_bytes(b"x" * (report.MAX_LOG_BYTES + 5000) + b"END")
    (root / "config.yaml").write_text("app:\n  web_port: 8765\n", encoding="utf-8")
    (root / "data").mkdir()
    (root / "data" / "prefs.json").write_text('{"main_volume": 1.0}', encoding="utf-8")
    v = root / "voices" / "alice" / "rvc"
    v.mkdir(parents=True)
    (v / "alice.pth").write_bytes(b"MODEL-BYTES")
    (root / "voices" / "alice" / "voice.yaml").write_text("name: alice\n", encoding="utf-8")


def test_report_contents_and_pruning(tmp_path, monkeypatch):
    _fake_root(tmp_path)
    path = report.make_report(tmp_path, {"mode": "rvc", "status": "error"}, nvidia_smi=False)
    assert path.parent == tmp_path / "data" / "reports" and path.name.startswith(report.PREFIX)
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        assert {"說明.txt", "info.json", "logs/app.log", "logs/rvc.log", "config.yaml", "data/prefs.json",
                "voices.txt"} <= names
        assert not any(n.endswith(".pth") for n in names), "不能放模型"
        info = json.loads(z.read("info.json"))
        assert info["state"] == {"mode": "rvc", "status": "error"} and "windows" in info and "engines" in info
        assert "boom" in z.read("logs/app.log").decode("utf-8")
        big = z.read("logs/rvc.log")
        assert big.endswith(b"END") and len(big) < report.MAX_LOG_BYTES + 200, "大的紀錄只留最後一段"
        assert "省略".encode() in big
        listing = z.read("voices.txt").decode("utf-8")
        assert "alice.pth  11 bytes" in listing, listing
        assert not any(b"MODEL-BYTES" in z.read(n) for n in names), "模型的內容不能進去"

    # 只留最近 KEEP 個
    out = tmp_path / "data" / "reports"
    for i in range(report.KEEP + 3):
        (out / f"{report.PREFIX}old{i}.zip").write_bytes(b"x")
    report._prune(out)
    assert len(list(out.glob(f"{report.PREFIX}*.zip"))) == report.KEEP


def test_crash_report_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "make_report", lambda root: (_ for _ in ()).throw(OSError("磁碟滿了")))
    assert report.crash_report(tmp_path) is None


def test_report_api(voice_dir, tmp_path, tts_url, rvc_port, monkeypatch):
    from fastapi.testclient import TestClient

    from app.web import EventHub, create_app

    ctrl, player, events = make_ctrl(voice_dir, tmp_path, tts_url, rvc_port)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "app.log").write_bytes(b"hello\n")
    shown = []
    monkeypatch.setattr(report, "reveal", shown.append)
    monkeypatch.setattr(report, "_run", lambda cmd: "fake nvidia-smi")
    client = TestClient(create_app(ctrl, EventHub(), data_dir="data"))
    j = client.post("/api/report").json()
    assert j["ok"] and j["name"].startswith(report.PREFIX), j
    path = Path(j["path"])
    assert path.is_file() and len(shown) == 1 and Path(shown[0]).resolve() == path, "要打開檔案總管選好它"
    with zipfile.ZipFile(path) as z:
        info = json.loads(z.read("info.json"))
        assert info["state"]["type"] == "state" and "logs" in info["state"], "介面的狀態（含最近的紀錄）要帶上"
        assert z.read("logs/app.log") == b"hello\n"
