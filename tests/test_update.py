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

from app import apply_update, sign, update  # noqa: E402

SEED = bytes(range(32))                 # 測試用的簽章私鑰
PUB = sign.public_key(SEED)


def make_zip(path, version="2026.12.12", files=None, base=1, hashes=None, seed=SEED, tamper=False):
    """做更新檔；seed=None 不簽，tamper=True 簽完再改 update.json。"""
    files = {"app/version.json": json.dumps({"version": version, "base": base}).encode(), **(files or {})}
    manifest = json.dumps({"version": version, "base": base, "files":
                           hashes or {n: hashlib.sha256(d).hexdigest() for n, d in files.items()}}).encode()
    with zipfile.ZipFile(path, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
        z.writestr("update.json", manifest + (b" " if tamper else b""))
        if seed is not None:
            z.writestr(update.SIG_NAME, sign.sign(seed, manifest))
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
            return io.BytesIO(json.dumps(self.rel if isinstance(self.rel, list) else [self.rel]).encode() if url == update.RELEASES_URL else self.data)

    e = Env()
    e.spawned, e.restarted, e.root, e.tmp = [], [], root, tmp_path
    e.rel = release(e.data)
    e.up = update.Updater(root=root, opener=e.opener, spawn=e.spawned.append,
                          on_restart=lambda: e.restarted.append(1), url="http://127.0.0.1:1", pubkey=PUB)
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


@pytest.mark.parametrize("break_it", ["truncate", "digest", "hash", "evil", "base", "version", "junk",
                                      "unsigned", "forged", "tampered"])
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
                    "junk": lambda: b"not a zip",
                    "unsigned": lambda: make_zip(z, files={"main.py": b"x"}, seed=None),
                    "forged": lambda: make_zip(z, files={"main.py": b"x"}, seed=b"\x07" * 32),
                    "tampered": lambda: make_zip(z, files={"main.py": b"x"}, tamper=True)}[break_it]()
        env.rel = release(env.data)
    env.up.check()
    env.up.install_async()
    finish(env.up)
    assert env.up.state == "available" and env.up.error
    assert not env.spawned and not env.restarted and not (env.root / "data/update").exists()
    assert not list(env.tmp.rglob("evil.txt"))
    if break_it == "base":
        assert "完整" in env.up.error
    if break_it in ("unsigned", "forged", "tampered"):
        assert "簽章" in env.up.error, env.up.error


def test_signature_rfc8032_vectors():
    sk = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    pk = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
    assert sign.public_key(sk) == pk and sign.sign(sk, b"") == sig and sign.verify(pk, b"", sig)
    assert not sign.verify(pk, b"x", sig) and not sign.verify(pk, b"", sig[:-1] + b"\x00") and not sign.verify(pk, b"", b"")


def test_no_public_key_means_no_install(env):
    """程式裡沒有公鑰（不該發生）：不下載、不安裝，叫他拿完整的包。"""
    up = update.Updater(root=env.root, opener=env.opener, spawn=env.spawned.append)
    assert up.pubkey is None
    up.check()
    up.install_async()
    finish(up)
    assert up.state == "available" and "完整" in up.error and not env.spawned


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
    (root / update.PUBKEY_FILE).write_text(PUB.hex(), encoding="ascii")
    r = make_update.make(root, version="2026.12.12", seed=SEED)
    names = zipfile.ZipFile(r["path"]).namelist()
    assert r["name"] == "vcl-update-2026.12.12.zip" and update.ASSET.fullmatch(r["name"])
    assert not [n for n in names if n.startswith(("voices", "data", "scripts/dev", "config")) or "pycache" in n]
    info = update.unpack(Path(r["path"]), tmp_path / "out", PUB)
    assert info["version"] == "2026.12.12" == update.read_version(root)["version"]
    assert (tmp_path / "out" / make_update.EXE).exists()
    assert update.PUBKEY_FILE in info["files"], "公鑰本身也跟著更新（換金鑰時用舊的私鑰簽新的公鑰）"
    with pytest.raises(update.UpdateError, match="簽章"):
        update.unpack(Path(r["path"]), tmp_path / "out2", sign.public_key(b"\x09" * 32))
    # 私鑰跟程式裡的公鑰不是一對：做的時候就擋下來
    with pytest.raises(ValueError, match="不是一對"):
        make_update.make(root, version="2026.12.13", seed=b"\x09" * 32)
    assert update.read_version(root)["version"] == "2026.12.12"


def test_new_key_and_missing_key(tmp_path, monkeypatch):
    (tmp_path / "app").mkdir()
    key = tmp_path / "k" / "update-signing.key"
    monkeypatch.setenv("VCL_UPDATE_KEY", str(key))
    assert make_update.key_path() == key
    with pytest.raises(FileNotFoundError, match="--new-key"):
        make_update.load_key(tmp_path)
    make_update.new_key(tmp_path)
    seed = make_update.load_key(tmp_path)
    assert update.read_pubkey(tmp_path) == sign.public_key(seed) and len(seed) == 32
    with pytest.raises(FileExistsError):
        make_update.new_key(tmp_path)           # 不能不小心蓋掉


def test_make_update_failure_keeps_version(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / make_update.EXE).write_text("x")
    for n in ("launcher/launcher.cs", "assets/app.ico"):
        (tmp_path / n).parent.mkdir()
        (tmp_path / n).write_text("x")
    time.sleep(0.05)
    (tmp_path / make_update.EXE).write_text("x")
    (tmp_path / "app/version.json").write_text('{"version": "2026.12.10", "base": 1}', encoding="utf-8")
    (tmp_path / update.PUBKEY_FILE).write_text(PUB.hex(), encoding="ascii")
    with pytest.raises(FileNotFoundError, match="缺少"):
        make_update.make(tmp_path, version="2026.12.12", seed=SEED)
    assert update.read_version(tmp_path)["version"] == "2026.12.10"


# ---------- 隔了很多版才更新 ----------
def test_skips_straight_to_newest_of_many(env):
    """中間隔了 15 版：直接拿最新的，順序亂、有草稿／測試版／沒附更新檔的都不影響。"""
    rels = [release(env.data, f"2026.12.{d}") for d in range(12, 27)]
    for r in rels:
        r["body"] = "改了 " + r["tag_name"]
    rels += [{**release(env.data, "2027.5.1"), "prerelease": True}, {**release(env.data, "2027.6.1"), "draft": True},
             {"tag_name": "v2027.1.1", "body": "完整包", "assets": [{"name": "full.rar", "browser_download_url": "x"}]},
             {"tag_name": "亂寫", "assets": None, "body": None}]
    env.rel = rels[::2] + rels[1::2]
    env.up.check()
    s = env.up.snapshot()
    assert (s["state"], s["latest"]) == ("available", "2026.12.26")
    assert s["notes"].index("v2026.12.26") < s["notes"].index("v2026.12.12")      # 沒更新到的每一版都列出來


def test_only_full_package_release_is_not_an_update(env):
    env.rel = [{"tag_name": "v2027.1.1", "body": "x", "assets": []}, release(env.data, "2026.12.11")]
    env.up.check()
    assert env.up.state == ""


COMPAT = Path(__file__).resolve().parent / "compat"


def _load(name):
    import importlib.util
    spec = importlib.util.spec_from_file_location("compat_" + name, COMPAT / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_first_released_updater_can_install_todays_update(env, monkeypatch):
    """別人手上最舊的更新程式（tests/compat 是 2026-12-11 第一版的原封不動副本，不要改）
    要看得懂現在做出來的更新檔，換檔之後跟現在的程式一模一樣。"""
    repo = Path(__file__).resolve().parent.parent
    old, helper = _load("update_v1"), _load("apply_update_v1")
    monkeypatch.setattr(make_update, "build_exe", lambda root: None)
    monkeypatch.setattr(make_update, "read_pubkey", lambda root: PUB)     # 測試用的金鑰，不用這台電腦的私鑰
    vf = repo / update.VERSION_FILE
    keep = vf.read_bytes()
    exe = repo / make_update.EXE
    made = not exe.exists()
    if made:
        exe.write_bytes(b"MZ")
    try:
        z = make_update.make(repo, version="2031.1.1", out=env.tmp / "vcl-update-2031.1.1.zip", seed=SEED)
    finally:
        vf.write_bytes(keep)
        if made:
            exe.unlink()
    data = Path(z["path"]).read_bytes()
    rel = release(data, "2031.1.1")
    import shutil
    shutil.copyfile(COMPAT / "update_v1.py", env.root / "app/update.py")
    spawned = []
    up = old.Updater(root=env.root, spawn=spawned.append,
                     opener=lambda url, timeout=0: io.BytesIO(json.dumps(rel).encode() if url == old.LATEST_URL else data))
    monkeypatch.setattr(old, "__file__", str(COMPAT / "update.py"))
    real_copy = shutil.copyfile
    monkeypatch.setattr(old.shutil, "copyfile", lambda a, b: real_copy(COMPAT / "apply_update_v1.py", b))
    up.check()
    assert up.latest == "2031.1.1"
    up.install_async()
    finish(up)
    assert up.state == "restarting", up.error
    d = env.root / "data/update"
    job = json.loads((d / "job.json").read_text(encoding="utf-8"))
    helper.swap(env.root, d / "new", d / "backup", job["files"])
    assert update.read_version(env.root)["version"] == "2031.1.1"
    for f in job["files"]:
        if f != update.VERSION_FILE and f != make_update.EXE:
            assert (env.root / f).read_bytes() == (repo / f).read_bytes()
    assert set(p.relative_to(repo).as_posix() for p in (repo / "app").rglob("*.py")) <= set(job["files"])


def test_engine_change_stops_small_update(tmp_path):
    """換了引擎或 Python 套件：舊版的人只拿到程式會打不開，做更新檔時就要擋下來。"""
    sp = tmp_path / "runtime/Lib/site-packages"
    (sp / "numpy-1.dist-info").mkdir(parents=True)
    (tmp_path / "engines/rvc/infer").mkdir(parents=True)
    (tmp_path / "engines/rvc/infer/a.py").write_text("x")
    (tmp_path / "scripts/dev").mkdir(parents=True)
    assert make_update.check_base(tmp_path, 1, False) == 1      # 第一次：記下來
    assert make_update.check_base(tmp_path, 1, False) == 1
    (sp / "newlib-2.dist-info").mkdir()
    with pytest.raises(make_update.BaseChanged):
        make_update.check_base(tmp_path, 1, False)
    assert make_update.check_base(tmp_path, 1, True) == 2
    assert make_update.check_base(tmp_path, 2, False) == 2


def test_program_runs_without_slimmed_packages():
    """打包時拿掉的套件（scripts/slim_rvc.txt）主程式不能一打開就 import。"""
    repo = Path(__file__).resolve().parent.parent
    prefix = "runtime/Lib/site-packages/"
    gone = [ln.strip()[len(prefix):] for ln in (repo / "scripts/slim_rvc.txt").read_text(encoding="utf-8").splitlines()
            if ln.startswith(prefix)]
    assert "torch" in gone and "onnxruntime" in gone
    code = f"""import sys
class Gone:
    def find_spec(self, name, path=None, target=None):
        if name.split('.')[0] in {set(gone)!r}: raise ModuleNotFoundError(name)
sys.meta_path.insert(0, Gone())
import main, app.controller, app.web, app.player, app.audio_io, app.engines, app.rewrite, app.rvc_client, app.sounds
import app.tts_client, app.voices, app.update, app.desktop, app.gpu, app.ytdl, app.winutil, app.segmenter, app.pipeline, app.stt
import app.report, app.sign, app.ctl.soundboard
import av, keyboard, sounddevice, uvicorn, websockets, certifi, scipy.signal
print('fine')"""
    r = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=repo, capture_output=True, text=True, timeout=60,
                       encoding="utf-8")
    assert r.stdout.strip() == "fine", r.stderr


def test_voice_pack_export_imports_back(tmp_path, monkeypatch):
    """打包工具做的聲音包：只有即時變聲要的檔案，匯入後能用。"""
    import pack_ui

    from app.voices import VoiceBank
    d = tmp_path / "voices" / "alice"
    (d / "rvc").mkdir(parents=True)
    (d / "voice.yaml").write_text("name: Alice\nrvc: {pitch: 3}\n", encoding="utf-8")
    for n in ("ref.wav", "ref.txt", "a.ckpt", "rvc/m.pth", "rvc/added_x.index", "rvc/trained_x.index", "rvc/notes.txt"):
        (d / n).write_bytes(b"x" * 100)
    monkeypatch.setattr(pack_ui, "ROOT", tmp_path)
    out = tmp_path / "out" / "alice.zip"
    assert sum(pack_ui.export_voice("alice", out)) > 200
    assert sorted(zipfile.ZipFile(out).namelist()) == ["alice/rvc/added_x.index", "alice/rvc/m.pth", "alice/voice.yaml"]
    bank = VoiceBank(tmp_path / "v2", None, overrides_path=tmp_path / "o.json", trash_dir=tmp_path / "t")
    key = bank.import_zip(out)
    assert bank.voices[key].has_rvc and bank.voices[key].rvc["pitch"] == 3
