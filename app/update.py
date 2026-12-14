"""一鍵更新：到 GitHub Releases 看有沒有新版，下載更新檔（只有程式，幾 MB），換檔後重開。

- 更新檔由 scripts/dev/make_update.py 產生（vcl-update-<版本>.zip），裡面有 update.json（版本、每個檔案的 SHA256）
  和 update.sig（用提供程式的人的私鑰簽 update.json 的 Ed25519 簽章）。程式裡附公鑰（app/update_key.pub），
  簽章不對就不安裝：就算 GitHub 帳號被盜、有人上傳假的更新檔，也裝不進別人的電腦。
- 真正換檔的是 app/apply_update.py：主程式結束後才動手，新版開不起來就換回舊的。
- data、voices、logs、config.yaml 一律不碰。
- base 是「底層」（引擎、runtime）的編號：換了引擎、小更新檔裝不下時加一，舊的 base 會被告知要拿完整的包。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

REPO = "END5876/voice-clone-live"
RELEASES_URL = f"https://api.github.com/repos/{REPO}/releases?per_page=30"
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
ASSET = re.compile(r"vcl-update-[0-9.]+\.zip")
CHECK_EVERY_S = 12 * 3600
MAX_BYTES = 500 * 1024 * 1024           # 下載檔上限
MAX_UNPACKED = 2 * 1024 ** 3            # 解開後上限
ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = "app/version.json"
KEEP = {"data", "voices", "logs", "dist", "config.yaml"}      # 使用者的東西，更新檔裡有也不收
PUBKEY_FILE = "app/update_key.pub"      # 驗證更新檔簽章的公鑰（hex）；私鑰只在做更新檔的電腦上
SIG_NAME = "update.sig"


class UpdateError(Exception):
    """訊息直接給使用者看。"""


def parse_version(v) -> tuple[int, ...]:
    """"v2026.12.11.2" → (2026, 12, 11, 2)；看不懂的回傳空的（比任何版本都舊）。"""
    s = str(v or "").strip().lstrip("vV")
    return tuple(int(x) for x in s.split(".")) if re.fullmatch(r"\d+(\.\d+)*", s) else ()


def read_version(root: Path = ROOT) -> dict:
    try:
        d = json.loads((Path(root) / VERSION_FILE).read_text(encoding="utf-8"))
        return {"version": str(d["version"]), "base": int(d.get("base", 1))}
    except (OSError, ValueError, KeyError, TypeError):
        return {"version": "", "base": 1}


def safe_name(name: str) -> bool:
    """更新檔裡的路徑能不能收：只能在程式資料夾裡面，不能碰使用者的資料。"""
    if not name or "\\" in name or ":" in name or name.startswith("/"):
        return False
    parts = PurePosixPath(name).parts
    # Windows 會忽略結尾的點和空白（"data." 就是 data），也不分大小寫
    if any(p in ("..", ".") or p != p.rstrip(". ") for p in name.split("/")):
        return False
    return bool(parts) and parts[0].lower() not in KEEP


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_pubkey(root: Path = ROOT) -> bytes | None:
    try:
        key = bytes.fromhex((Path(root) / PUBKEY_FILE).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return key if len(key) == 32 else None


def unpack(zip_path: Path, dest: Path, pubkey: bytes | None = None) -> dict:
    """解開並核對每個檔案，回傳 update.json 的內容。任何一個不對就丟 UpdateError，不會只裝一半。
    pubkey 有給就先驗證 update.json 的簽章（每個檔案的 SHA256 都在 update.json 裡，簽它就等於簽了全部），不對就什麼都不解開。"""
    from .sign import verify
    bad = UpdateError("下載的更新檔不完整，再試一次")
    try:
        with zipfile.ZipFile(zip_path) as z:
            raw = z.read("update.json")
            if pubkey is not None:
                try:
                    sig = z.read(SIG_NAME)
                except KeyError:
                    sig = b""
                if not verify(pubkey, raw, sig):
                    raise UpdateError("更新檔的簽章不對，可能不是提供程式的人發布的，沒有安裝。跟提供程式的人說一聲")
            info = json.loads(raw)
            files = info["files"]
            if not parse_version(info["version"]) or not files or VERSION_FILE not in files:
                raise bad
            if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
                raise bad
            for name, want in files.items():
                if not safe_name(name):
                    raise UpdateError(f"更新檔裡有不該有的檔案（{name}），沒有安裝")
                out = dest / name
                out.parent.mkdir(parents=True, exist_ok=True)
                with z.open(name) as src, open(out, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                if sha256(out) != want:
                    raise bad
            return info
    except (zipfile.BadZipFile, KeyError, ValueError, TypeError, AttributeError) as e:
        raise bad from e


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    try:                # 剛裝好的 Windows 憑證庫可能還沒有 GitHub 用的根憑證
        import certifi
        ctx.load_verify_locations(certifi.where())
    except Exception:  # noqa: BLE001
        pass
    return ctx


def _open(url: str, timeout: float = 20):
    req = urllib.request.Request(url, headers={"User-Agent": "updater", "Accept": "*/*"})
    return urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())  # noqa: S310 — 網址都是固定的 https


class Updater:
    """狀態 state："" 沒事／checking／available／downloading／restarting。error 是給使用者看的原因。"""

    def __init__(self, on_change=lambda: None, on_restart=lambda: None, log=lambda kind, text: None,
                 root: Path = ROOT, opener=_open, spawn=None, url: str = "", argv=(), pubkey: bytes | None = None):
        self.root = Path(root)
        self.pubkey = pubkey if pubkey is not None else read_pubkey(self.root)
        self.on_change, self.on_restart, self.log = on_change, on_restart, log
        self.opener, self.spawn = opener, spawn or self._spawn
        self.url, self.argv = url, list(argv)
        self.info = read_version(self.root)
        self.enabled = not (self.root / ".git").exists()      # 開發資料夾不更新，免得蓋掉還沒存的程式
        self.state, self.error, self.latest, self.notes = "", "", "", ""
        self.percent = 0
        self.checked = False        # 使用者按「檢查更新」而且已經是最新版
        self._asset: dict = {}
        self._lock = threading.Lock()

    @property
    def dir(self) -> Path:
        return self.root / "data" / "update"

    def snapshot(self) -> dict:
        return {"version": self.info["version"], "enabled": self.enabled, "state": self.state, "error": self.error,
                "latest": self.latest, "notes": self.notes, "percent": self.percent, "checked": self.checked}

    def _set(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self.on_change()

    # ---------- 檢查 ----------
    def start(self, delay: float = 5):
        """程式開著時在背景檢查：剛開的時候一次，之後每 12 小時一次。"""
        if not self.enabled:
            return

        def loop():
            time.sleep(delay)
            while True:
                self.check(manual=False)
                time.sleep(CHECK_EVERY_S)
        threading.Thread(target=loop, name="update-check", daemon=True).start()

    def check_async(self):
        if not self.enabled:
            raise ValueError("這是開發用的資料夾，不會自動更新")
        threading.Thread(target=self.check, name="update-check-now", daemon=True).start()

    def check(self, manual: bool = True):
        with self._lock:
            if self.state in ("checking", "downloading", "restarting"):
                return
            before, self.state = self.state, "checking"
        if manual:
            self._set(error="", checked=False)
        try:
            found = self._fetch_latest()
        except Exception as e:  # noqa: BLE001 — 沒網路、GitHub 掛了：自動檢查不吵使用者
            print(f"[更新] 檢查失敗：{e}", flush=True)
            self._set(state=before, **({"error": "連不到更新伺服器，檢查網路後再試一次"} if manual else {}))
            return
        if found:
            self._set(state="available", latest=found["version"], notes=found["notes"], _asset=found)
        else:
            self._set(state="", checked=manual)

    def _fetch_latest(self) -> dict | None:
        try:
            with self.opener(RELEASES_URL) as r:
                rels = json.loads(r.read(5_000_000))
        except urllib.error.HTTPError as e:
            if e.code == 404:           # 還沒發布過任何版本
                return None
            raise
        # 更新檔是完整的程式，不管隔了幾版都直接跳到最新的；沒附更新檔的 Release（例如只放完整包）略過
        found, notes = None, []
        mine = parse_version(self.info["version"])
        for rel in sorted((r for r in rels if not r.get("draft") and not r.get("prerelease")),
                          key=lambda r: parse_version(r.get("tag_name")), reverse=True):
            version = str(rel.get("tag_name") or "").strip().lstrip("vV")
            if parse_version(version) <= mine:
                break
            if body := str(rel.get("body") or "").strip():
                notes.append(body)      # 中間沒更新到的版本改了什麼也一起列，新的在上面
            for a in rel.get("assets") or []:
                url = str(a.get("browser_download_url") or "")
                if not found and ASSET.fullmatch(str(a.get("name") or "")) and url.startswith(DOWNLOAD_PREFIX):
                    found = {"version": version, "url": url, "size": int(a.get("size") or 0),
                             "digest": str(a.get("digest") or "")}
        if found:
            found["notes"] = "\n".join(notes)[:600]
        return found

    # ---------- 安裝 ----------
    def install_async(self):
        if not self.enabled:
            raise ValueError("這是開發用的資料夾，不會自動更新")
        with self._lock:
            if self.state != "available":
                raise ValueError("現在沒有可以安裝的更新")
            self.state = "downloading"
        self._set(error="", percent=0)
        threading.Thread(target=self._install, name="update-install", daemon=True).start()

    def _install(self):
        try:
            shutil.rmtree(self.dir, ignore_errors=True)
            new = self.dir / "new"
            new.mkdir(parents=True, exist_ok=True)
            zip_path = self.dir / "update.zip"
            if self.pubkey is None:
                raise UpdateError("這個版本少了驗證更新檔的金鑰（app\\update_key.pub），沒辦法自動更新，"
                                  "跟提供程式的人拿新的完整壓縮檔")
            self._download(zip_path)
            info = unpack(zip_path, new, self.pubkey)
            if parse_version(info["version"]) != parse_version(self.latest):
                raise UpdateError("更新檔的版本不對，跟提供程式的人說一聲")
            if int(info.get("base", 1)) > self.info["base"]:
                raise UpdateError("這一版換了變聲引擎，沒辦法直接更新，要跟提供程式的人拿新的完整壓縮檔")
            zip_path.unlink(missing_ok=True)
            helper = self.dir / "apply_update.py"       # 用複製的那份跑，它才能連自己都更新
            shutil.copyfile(Path(__file__).with_name("apply_update.py"), helper)
            (self.dir / "job.json").write_text(json.dumps({
                "pid": os.getpid(), "root": str(self.root), "url": self.url, "argv": self.argv,
                "version": info["version"], "files": sorted(info["files"])}, ensure_ascii=False), encoding="utf-8")
            self.spawn(helper)
        except UpdateError as e:
            return self._fail(str(e))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            print(f"[更新] 下載失敗：{e}", flush=True)
            return self._fail("下載更新時網路斷了，再試一次")
        except Exception as e:  # noqa: BLE001
            print(f"[更新] 失敗：{e!r}", flush=True)
            return self._fail(f"更新沒有成功（{e}）。現在的版本可以繼續用")
        self._set(state="restarting")
        self.on_restart()

    def _fail(self, why: str):
        shutil.rmtree(self.dir, ignore_errors=True)
        self._set(state="available", error=why)

    def _download(self, dest: Path):
        want, digest, got, h = self._asset["size"], self._asset["digest"], 0, hashlib.sha256()
        with self.opener(self._asset["url"], timeout=30) as r, open(dest, "wb") as f:
            while chunk := r.read(1 << 18):
                got += len(chunk)
                if got > MAX_BYTES:
                    raise UpdateError("更新檔太大，沒有安裝")
                f.write(chunk)
                h.update(chunk)
                pct = min(99, got * 100 // want) if want else 0
                if pct >= self.percent + 5:
                    self._set(percent=pct)
        if (want and got != want) or (digest.startswith("sha256:") and h.hexdigest() != digest[7:].lower()):
            raise UpdateError("下載的更新檔不完整，再試一次")

    def _spawn(self, helper: Path):
        exe = Path(sys.executable)
        quiet = exe.with_name("pythonw.exe")
        subprocess.Popen([str(quiet if quiet.exists() else exe), "-X", "utf8", str(helper)],  # noqa: S603
                         cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
