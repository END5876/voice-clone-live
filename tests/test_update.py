"""一鍵更新：版本比較、檢查、下載核對、解壓防護、換檔與失敗時換回、做更新檔。不連真的網路。"""
import hashlib
import io
import json
import subprocess
import sys
import time
import urllib.error
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "dev"))
import make_update  # noqa: E402

from app import apply_update, update  # noqa: E402


def make_zip(path, version="2026.12.12", files=None, base=1, hashes=None):
    files = {"app/version.json": json.dumps({"version": version, "base": base}).encode(), **(files or {})}
    with zipfile.ZipFile(path, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
        z.writestr("update.json", json.dumps({"version": version, "base": base, "files":
                   hashes or {n: hashlib.sha256(d).hexdigest() for n, d in files.items()}}))
    return Path(path).read_bytes()


def release(data, version="2026.12.12", **kw):
    name = f"vcl-update-{version}.zip"
    asset = {"name": name, "size": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
             "browser_download_url": update.DOWNLOAD_PREFIX + f"v{version}/{name}", **kw}
    return {"tag_name": "v" + version, "body": "修好了東西", "assets": [asset]}


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "root"
    (root / "app").mkdir(parents=True)
    (root / "app/version.json").write_text('{"version": "2026.12.11", "base": 1}', encoding="utf-8")

    class Env:
        data = make_zip(tmp_path / "u.zip", files={"main.py": b"new"})
        rel = None
        err = None
        spawned, restarted = [], []

        def opener(self, url, timeout=0):
            if self.err:
                raise self.err
            return io.BytesIO(json.dumps(self.rel).encode() if url == update.LATEST_URL else self.data)

    e = Env()
    e.spawned, e.restarted, e.root, e.tmp = [], [], root, tmp_path
    e.rel = release(e.data)
    e.up = update.Updater(root=root, opener=e.opener, spawn=e.spawned.append,
                          on_restart=lambda: e.restarted.append(1), url="http://127.0.0.1:1")
    return e


def finish(up, t=10):
    end = time.time() + t
    while up.state == "downloading" and time.time() < end:
        time.sleep(0.02)


def test_versions():
    p = update.parse_version
    assert p("v2026.12.11") == (2026, 12, 11) < p("2026.12.11.2") < p("2026.12.12") < p("2027.1.1")
    assert p("2026.12.9") < p("2026.12.10")
    assert p("亂寫") == p(None) == p("1..2") == ()


def test_next_version():
    n = make_update.next_version
    assert n("2026.12.10", "2026.12.11") == "2026.12.11"
    assert n("2026.12.11", "2026.12.11") == "2026.12.11.2"
    assert n("2026.12.11.2", "2026.12.11") == "2026.12.11.3"
    assert n("", "2027.01.05") == "2027.1.5"
    assert update.parse_version(n("2026.12.20", "2026.12.11")) > (2026, 12, 20)


@pytest.mark.parametrize("name", ["../x", "app/../../x", "/x", "C:/x", "app\\x", "data/x", "Data/x", "voices/a/b",
                                  "logs/x", "config.yaml", "", "data./x", "data /x", "./data/x", "app//x/..", "x:y"])
def test_unsafe_names(name):
    assert not update.safe_name(name)


@pytest.mark.parametrize("name", ["main.py", "app/web.py", "變聲裊器.exe", "engines/ffmpeg/ffmpeg.exe"])
def test_safe_names(name):
    assert update.safe_name(name)


def test_check_finds_new_version(env):
    env.up.check()
    s = env.up.snapshot()
    assert (s["state"], s["latest"], s["notes"]) == ("available", "2026.12.12", "修好了東西")


def test_check_up_to_date_and_no_release(env):
    env.rel = release(env.data, "2026.12.11")
    env.up.check()
    assert env.up.state == "" and env.up.checked
    env.err = urllib.error.HTTPError("u", 404, "x", {}, None)
    env.up.check()
    assert env.up.state == "" and env.up.error == ""


def test_check_ignores_assets_from_elsewhere(env):
    env.rel = release(env.data, browser_download_url="https://evil.example/vcl-update-2026.12.12.zip")
    env.up.check()
    assert env.up.state == ""


def test_check_offline_is_quiet_unless_manual(env):
    env.err = urllib.error.URLError("no net")
    env.up.check(manual=False)
    assert env.up.error == "" and env.up.state == ""
    env.up.check()
    assert "網路" in env.up.error


def test_install_prepares_job_and_restarts(env):
    env.up.check()
    env.up.install_async()
    finish(env.up)
    assert env.up.state == "restarting" and env.restarted == [1]
    job = json.loads((env.root / "data/update/job.json").read_text(encoding="utf-8"))
    assert job["version"] == "2026.12.12" and "main.py" in job["files"]
    assert (env.root / "data/update/new/main.py").read_bytes() == b"new"
    assert env.spawned[0].read_bytes() == Path(apply_update.__file__).read_bytes()
    assert not (env.root / "main.py").exists()      # 主程式結束前不動


@pytest.mark.parametrize("break_it", ["truncate", "digest", "hash", "evil", "base", "version", "junk"])
def test_bad_downloads_install_nothing(env, break_it):
    z = env.tmp / "b.zip"
    if break_it == "truncate":
        env.data = env.data[:-10]
    elif break_it == "digest":
        env.rel = release(env.data, digest="sha256:" + "0" * 64)
    else:
        env.data = {"hash": lambda: make_zip(z, files={"main.py": b"x"}, hashes={"app/version.json": "0", "main.py": "0"}),
                    "evil": lambda: make_zip(z, files={"../evil.txt": b"x"}),
                    "base": lambda: make_zip(z, base=2),
                    "version": lambda: make_zip(z, version="2026.12.13"),
                    "junk": lambda: b"not a zip"}[break_it]()
        env.rel = release(env.data)
    env.up.check()
    env.up.install_async()
    finish(env.up)
    assert env.up.state == "available" and env.up.error
    assert not env.spawned and not env.restarted and not (env.root / "data/update").exists()
    assert not list(env.tmp.rglob("evil.txt"))
    if break_it == "base":
        assert "完整" in env.up.error


def test_dev_folder_never_updates(env):
    (env.root / ".git").mkdir()
    up = update.Updater(root=env.root, opener=env.opener)
    assert up.enabled is False
    with pytest.raises(ValueError):
        up.install_async()
    with pytest.raises(ValueError):
        up.check_async()


def test_install_needs_available(env):
    with pytest.raises(ValueError):
        env.up.install_async()


# ---------- 換檔 ----------
def _tree(tmp_path):
    root, new, backup = tmp_path / "r", tmp_path / "new", tmp_path / "bak"
    for d in (root / "app", new / "app", backup):
        d.mkdir(parents=True)
    (root / "main.py").write_text("old")
    (root / "app/a.py").write_text("old")
    (new / "main.py").write_text("new")
    (new / "app/a.py").write_text("new")
    (new / "app/b.py").write_text("new")
    return root, new, backup, ["app/a.py", "app/b.py", "main.py"]


def test_swap_and_rollback(tmp_path):
    root, new, backup, files = _tree(tmp_path)
    done = apply_update.swap(root, new, backup, files)
    assert [(root / f).read_text() for f in files] == ["new"] * 3
    apply_update.rollback(root, backup, done)
    assert (root / "main.py").read_text() == (root / "app/a.py").read_text() == "old"
    assert not (root / "app/b.py").exists()


def test_swap_failure_restores(tmp_path, monkeypatch):
    root, new, backup, files = _tree(tmp_path)
    real = apply_update.put

    def put(src, dst, tries=20):
        if dst.name == "main.py" and src.read_text() == "new":
            raise PermissionError("鎖住")
        real(src, dst, tries)
    monkeypatch.setattr(apply_update, "put", put)
    with pytest.raises(OSError):
        apply_update.swap(root, new, backup, files)
    assert (root / "app/a.py").read_text() == "old" and not (root / "app/b.py").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="只有 Windows")
def test_put_replaces_running_exe(tmp_path):
    """正在執行的 exe 不能蓋掉，要改名讓開。"""
    import shutil
    exe = tmp_path / "t.exe"
    shutil.copy(r"C:\Windows\System32\PING.EXE", exe)
    p = subprocess.Popen([str(exe), "-n", "30", "127.0.0.1"], stdout=subprocess.DEVNULL)
    try:
        src = tmp_path / "n.exe"
        src.write_bytes(b"new")
        apply_update.put(src, exe, tries=1)
        assert exe.read_bytes() == b"new"
    finally:
        p.kill()
        p.wait()


SERVER = """import json, sys
from http.server import *
v = json.load(open('app/version.json'))['version']
class H(BaseHTTPRequestHandler):
    def do_GET(s):
        s.send_response(200); s.end_headers(); s.wfile.write(json.dumps({'update': {'version': v}}).encode())
        s.server.n = getattr(s.server, 'n', 0) + 1
    def log_message(s, *a): pass
h = HTTPServer(('127.0.0.1', int(sys.argv[1])), H); h.timeout = 10
for _ in range(1): h.handle_request()
"""


@pytest.mark.skipif(sys.platform != "win32", reason="只有 Windows")
@pytest.mark.parametrize("good", [True, False])
def test_apply_end_to_end(tmp_path, monkeypatch, good):
    """真的等行程結束、換檔、打開；新版一開就壞掉的話換回舊版。"""
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    root, here = tmp_path / "r", tmp_path / "r" / "data" / "update"
    (root / "app").mkdir(parents=True)
    (here / "new" / "app").mkdir(parents=True)
    (root / "app/version.json").write_text('{"version": "1"}')
    (root / "main.py").write_text("open('old_ran.txt','w').write('1')")
    (here / "new/app/version.json").write_text('{"version": "2"}')
    (here / "new/main.py").write_text(SERVER if good else "raise SystemExit(3)")
    boxes = []
    monkeypatch.setattr(apply_update, "message_box", boxes.append)
    old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"])
    ok = apply_update.run({"pid": old.pid, "root": str(root), "url": f"http://127.0.0.1:{port}", "argv": [str(port)],
                           "version": "2", "files": ["app/version.json", "main.py"]}, here)
    assert old.wait(1) == 0
    assert ok is good
    assert json.loads((root / "app/version.json").read_text())["version"] == ("2" if good else "1")
    if good:
        assert not boxes
    else:
        assert "換回" in boxes[0]
        end = time.time() + 10
        while not (root / "old_ran.txt").exists() and time.time() < end:
            time.sleep(0.1)
        assert (root / "old_ran.txt").exists()


# ---------- 做更新檔 ----------
def test_make_update_roundtrip(tmp_path):
    root = tmp_path / "p"
    for n in ("app/web.py", "app/__pycache__/x.pyc", "rvc_bridge/a.py", "scripts/a.ps1", "scripts/dev/secret.py",
              "main.py", "requirements.txt", "start.bat", "使用說明.txt", "疑難排解-給AI看.md",
              "launcher/launcher.cs", "assets/app.ico", "voices/alice/voice.yaml", "data/prefs.json", "config.yaml",
              make_update.EXE):
        (root / n).parent.mkdir(parents=True, exist_ok=True)
        (root / n).write_text(n, encoding="utf-8")
    (root / "app/version.json").write_text('{"version": "2026.12.10", "base": 1}', encoding="utf-8")
    r = make_update.make(root, version="2026.12.12")
    names = zipfile.ZipFile(r["path"]).namelist()
    assert r["name"] == "vcl-update-2026.12.12.zip" and update.ASSET.fullmatch(r["name"])
    assert not [n for n in names if n.startswith(("voices", "data", "scripts/dev", "config")) or "pycache" in n]
    info = update.unpack(Path(r["path"]), tmp_path / "out")
    assert info["version"] == "2026.12.12" == update.read_version(root)["version"]
    assert (tmp_path / "out" / make_update.EXE).exists()


def test_make_update_failure_keeps_version(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / make_update.EXE).write_text("x")
    for n in ("launcher/launcher.cs", "assets/app.ico"):
        (tmp_path / n).parent.mkdir()
        (tmp_path / n).write_text("x")
    time.sleep(0.05)
    (tmp_path / make_update.EXE).write_text("x")
    (tmp_path / "app/version.json").write_text('{"version": "2026.12.10", "base": 1}', encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        make_update.make(tmp_path, version="2026.12.12")
    assert update.read_version(tmp_path)["version"] == "2026.12.10"
