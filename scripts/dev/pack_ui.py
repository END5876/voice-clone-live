"""打包工具（網頁）：發布更新（make_update.py）、本體包（package.ps1 -Edition rvc -NoVoices）、聲音包（一個聲音一個 zip）。

    scripts\\dev\\打包工具.bat          （或 runtime\\python.exe -X utf8 scripts\\dev\\pack_ui.py）

只用標準函式庫＋PyYAML，主程式的 runtime 或 .venv 都能跑。只聽 127.0.0.1；關掉主控台就結束（打包中的也會一起停）。
選過的聲音與壓縮方式記在 data\\pack_ui.json。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
import zipfile
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_update  # noqa: E402 — 同一個資料夾的 make_update.py

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
PORT = 8790
URL = f"http://127.0.0.1:{PORT}"
PREFS = ROOT / "data" / "pack_ui.json"
DIST = ROOT / "dist"
# 跟 package.ps1 的 -Edition rvc 一樣的內容（預估大小用；排除的 __pycache__ 這些沒扣，實際會小一點）
BASE_ITEMS = ["變聲裊器.exe", "app", "rvc_bridge", "scripts", "runtime", "config.yaml", "main.py",
              "requirements.txt", "start.bat", "使用說明.txt", "疑難排解-給AI看.md", "drivers", "engines/rvc", "engines/yt-dlp",
              "engines/ffmpeg"]
COMPRESSION = ("fast", "store", "small")


VOICE_DIR = DIST / "聲音包"


def slim_paths() -> list[Path]:
    """打包時不放的東西（跟 package.ps1 讀同一份清單）。"""
    lines = (ROOT / "scripts" / "slim_rvc.txt").read_text(encoding="utf-8").splitlines()
    return [ROOT / s.strip() for s in lines if s.strip() and not s.startswith("#")]


def dir_size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    total = 0
    for dp, _, files in os.walk(p):
        for f in files:
            try:
                total += os.stat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return total


def read_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def list_voices() -> list[dict]:
    overrides = read_json(ROOT / "data" / "overrides.json", {}).get("rvc", {})
    out = []
    vdir = ROOT / "voices"
    for d in sorted(vdir.iterdir() if vdir.is_dir() else [], key=lambda d: d.name.lower()):
        if not d.is_dir() or d.name[0] in "_.":
            continue
        try:
            meta = yaml.safe_load((d / "voice.yaml").read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            meta = {}
        rvc = d / "rvc"
        has_rvc = rvc.is_dir() and any(rvc.glob("*.pth"))
        pitch = int((meta.get("rvc") or {}).get("pitch") or 0)
        mine = (overrides.get(d.name.lower()) or overrides.get(d.name) or {}).get("pitch")
        out.append({
            "key": d.name,
            "name": str(meta.get("name") or d.name),
            "rvc": has_rvc,
            "size": dir_size(rvc) + ((d / "voice.yaml").stat().st_size if (d / "voice.yaml").exists() else 0) if has_rvc else 0,
            "pitch": pitch,                                   # 對方拿到的（voice.yaml）
            "my_pitch": None if mine is None else int(mine),  # 自己介面上調的（不會跟著進包）
        })
    return out


def list_dist() -> list[dict]:
    if not DIST.is_dir():
        return []
    files = sorted([*DIST.glob("*.rar"), *DIST.glob("*.zip")], key=lambda p: p.stat().st_mtime, reverse=True)
    return [{"name": p.name, "size": p.stat().st_size, "time": p.stat().st_mtime} for p in files]


class Base:
    """主程式、引擎這些每次都一樣的部分有多大（啟動時在背景算一次）。"""
    size: int | None = None

    @classmethod
    def compute(cls):
        cls.size = (sum(dir_size(ROOT / i) for i in BASE_ITEMS if (ROOT / i).exists())
                    - sum(dir_size(p) for p in slim_paths() if p.exists()) - dir_size(ROOT / "engines" / "rvc" / "TEMP"))


class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self._reset()

    def _reset(self):
        self.proc: subprocess.Popen | None = None
        self.state = "idle"          # idle / running / done / error / cancelled
        self.lines: deque[str] = deque(maxlen=200)
        self.percent = 0
        self.current = ""
        self.out = ""
        self.size = 0
        self.error = ""
        self.started = 0.0
        self.ended = 0.0
        self.voices: list[str] = []
        self.compression = "fast"

    def snapshot(self) -> dict:
        with self.lock:
            return {"state": self.state, "percent": self.percent, "current": self.current, "out": self.out,
                    "size": self.size, "error": self.error, "voices": self.voices, "compression": self.compression,
                    "elapsed": ((self.ended or time.time()) - self.started) if self.started else 0,
                    "log": list(self.lines)[-40:]}

    def start(self, voices: list[str], compression: str):
        with self.lock:
            if self.state == "running":
                raise ValueError("已經在打包了")
            self._reset()
            self.state, self.started = "running", time.time()
            self.voices, self.compression = voices, compression
        script = ROOT / "scripts" / "package.ps1"
        which = "-Voices '{}'".format(",".join(voices).replace("'", "''")) if voices else "-NoVoices"
        cmd = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; $ErrorActionPreference = 'Stop'; "
               f"& '{script}' -Edition rvc {which} -Compression {compression}")
        self.proc = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
                                     cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        threading.Thread(target=self._read, daemon=True).start()

    @staticmethod
    def _decode(b: bytes) -> str:
        try:
            return b.decode("utf-8")
        except UnicodeDecodeError:
            return b.decode("cp950", "replace")

    def _read(self):
        buf = b""
        proc = self.proc
        while True:
            chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            # WinRAR 的百分比用退格（\b）原地更新，沒有換行；\r、\n、\b 都當作分隔
            parts = re.split(rb"[\r\n\x08]+", buf)
            buf = parts.pop()
            for raw in parts:
                self._line(self._decode(raw).strip())
        if buf:
            self._line(self._decode(buf).strip())
        code = proc.wait()
        with self.lock:
            self.ended = time.time()
            if self.state == "cancelled":
                return
            if code == 0 and self.out and Path(self.out).exists():
                self.state, self.percent = "done", 100
                self.size = Path(self.out).stat().st_size
            else:
                self.state = "error"
                errs = [l for l in self.lines if not l.startswith(("Adding", "加入"))]
                self.error = (errs[-1] if errs else f"打包失敗（代碼 {code}）")

    def _line(self, s: str):
        if not s or s in ("OK", "確定"):     # WinRAR 每個檔案做完印的（中文版是「確定」）
            return
        with self.lock:
            m = re.fullmatch(r"(\d{1,3})%", s)
            if m:
                self.percent = min(99, int(m.group(1)))
                return
            m = re.match(r"輸出：(.+?\.rar)", s)
            if m:
                self.out = m.group(1)
            m = re.match(r"(?:Adding|加入)\s+(.+?)(?:\s+(\d{1,3})%)?\s*(?:OK)?$", s)
            if m:
                self.current = m.group(1)
                if m.group(2):
                    self.percent = min(99, int(m.group(2)))
                return
            self.lines.append(s)

    def cancel(self):
        with self.lock:
            if self.state != "running" or not self.proc:
                return
            self.state = "cancelled"
            self.ended = time.time()
            pid, out = self.proc.pid, self.out
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            pass
        if out:
            for _ in range(10):          # WinRAR 剛被結束時檔案可能還鎖著
                try:
                    Path(out).unlink(missing_ok=True)
                    break
                except OSError:
                    time.sleep(0.5)


JOB = Job()


class VoiceJob:
    """聲音包：每個聲音一個 zip（voice.yaml＋rvc，拖進變聲裊器就能用），放在 dist\\聲音包。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.state, self.done, self.total, self.current, self.error, self.percent = "idle", 0, 0, "", "", 0

    def snapshot(self) -> dict:
        with self.lock:
            return {"state": self.state, "done": self.done, "total": self.total, "current": self.current,
                    "error": self.error, "percent": self.percent}

    def start(self, keys: list[str]):
        with self.lock:
            if self.state == "running":
                raise ValueError("已經在做聲音包了")
            self.state, self.done, self.total, self.error, self.percent = "running", 0, len(keys), "", 0
        threading.Thread(target=self._run, args=(keys,), daemon=True).start()

    def _run(self, keys):
        try:
            total, copied = max(1, sum(f.stat().st_size for k in keys for f in voice_files(k))), 0
            for k in keys:
                self.current = k
                for n in export_voice(k, VOICE_DIR / f"{k}.zip"):
                    copied += n
                    self.percent = min(99, copied * 100 // total)
                self.done += 1
            with self.lock:
                self.state, self.percent = "done", 100
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.state, self.error = "error", f"{self.current} 沒做成：{e}"


def voice_files(key: str) -> list[Path]:
    """聲音包裡放的：即時變聲要的就好（參考音、語音克隆權重不放）。索引只放 added_（trained_ 不能用）。"""
    d = ROOT / "voices" / key
    out = [d / "voice.yaml"] if (d / "voice.yaml").exists() else []
    return out + sorted(f for f in (d / "rvc").rglob("*")
                        if f.is_file() and f.suffix in (".pth", ".index") and not f.name.startswith("trained_"))


def _zip_info(f: Path, name: str) -> zipfile.ZipInfo:
    zi = zipfile.ZipInfo.from_file(f, name)
    zi.compress_type = zipfile.ZIP_DEFLATED
    return zi


def export_voice(key: str, out: Path):
    """寫成 zip，一路 yield 寫了多少位元組。模型檔壓不太小，用最快的壓縮。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".part")
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            for f in voice_files(key):
                name = f"{key}/{f.relative_to(ROOT / 'voices' / key).as_posix()}"
                with open(f, "rb") as src, z.open(_zip_info(f, name), "w", force_zip64=True) as dst:
                    while chunk := src.read(1 << 20):
                        dst.write(chunk)
                        yield len(chunk)
        tmp.replace(out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


VOICES = VoiceJob()


def info() -> dict:
    prefs = read_json(PREFS, {})
    today = DIST / f"變聲裊器-本體-{time.strftime('%Y%m%d')}.rar"
    free = shutil.disk_usage(ROOT).free
    return {"voices": list_voices(), "dist": list_dist(), "base": Base.size, "free": free,
            "today": today.name if today.exists() else None,
            "picked": prefs.get("voices"), "compression": prefs.get("compression", "fast"),
            "version": make_update.read_version(ROOT)["version"],
            "voice_dir": VOICE_DIR.is_dir(),
            "app_running": not _port_free(8765)}


def _port_free(port: int) -> bool:
    import socket
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _ok_host(self) -> bool:
        return self.headers.get("Host", "") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _send(self, code: int, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._ok_host():
            return self._send(403, {"error": "forbidden"})
        if self.path in ("/", "/index.html"):
            return self._send(200, (HERE / "pack_ui.html").read_bytes(), "text/html; charset=utf-8")
        if self.path == "/icon.png":
            return self._send(200, (ROOT / "app" / "static" / "icon.png").read_bytes(), "image/png")
        if self.path == "/api/info":
            return self._send(200, info())
        if self.path == "/api/status":
            return self._send(200, {**JOB.snapshot(), "voice_job": VOICES.snapshot()})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        # 自訂標頭：別的網站的頁面要送這個得先問過（preflight），這裡不回應 OPTIONS，所以送不進來
        if not self._ok_host() or self.headers.get("X-Pack") != "1":
            return self._send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        try:
            if self.path == "/api/start":
                voices = [str(v) for v in body.get("voices") or []]
                comp = body.get("compression", "fast")
                have = {v["key"]: v for v in list_voices()}
                if VOICES.snapshot()["state"] == "running":
                    raise ValueError("正在做聲音包，等它做完再打包")
                bad = [v for v in voices if v not in have or not have[v]["rvc"]]
                if bad:
                    raise ValueError(f"這些聲音不能放進去：{'、'.join(bad)}")
                if comp not in COMPRESSION:
                    raise ValueError("壓縮方式不對")
                PREFS.parent.mkdir(exist_ok=True)
                PREFS.write_text(json.dumps({**read_json(PREFS, {}), "compression": comp}, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
                JOB.start(voices, comp)
                return self._send(200, JOB.snapshot())
            if self.path == "/api/voices":
                have = {v["key"] for v in list_voices() if v["rvc"]}
                keys = [str(v) for v in body.get("voices") or [] if str(v) in have]
                if not keys:
                    raise ValueError("至少選一個聲音")
                if JOB.snapshot()["state"] == "running":
                    raise ValueError("正在打包，等它做完再做聲音包")
                PREFS.parent.mkdir(exist_ok=True)
                PREFS.write_text(json.dumps({**read_json(PREFS, {}), "voices": keys}, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
                VOICES.start(keys)
                return self._send(200, VOICES.snapshot())
            if self.path == "/api/update":
                if JOB.snapshot()["state"] == "running":
                    raise ValueError("正在打包，等它做完再做更新檔")
                try:
                    return self._send(200, make_update.make(ROOT))
                except (OSError, subprocess.CalledProcessError) as e:
                    raise ValueError(f"做不出更新檔：{e}") from e
            if self.path == "/api/cancel":
                JOB.cancel()
                return self._send(200, JOB.snapshot())
            if self.path == "/api/reveal":
                if body.get("voices"):
                    VOICE_DIR.mkdir(parents=True, exist_ok=True)
                    subprocess.Popen(["explorer", str(VOICE_DIR)])
                    return self._send(200, {"ok": True})
                name = Path(str(body.get("name") or "")).name
                target = DIST / name
                if name and target.exists():
                    subprocess.Popen(["explorer", f"/select,{target}"])
                else:
                    DIST.mkdir(exist_ok=True)
                    subprocess.Popen(["explorer", str(DIST)])
                return self._send(200, {"ok": True})
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        self._send(404, {"error": "not found"})


def main():
    os.chdir(ROOT)
    if not _port_free(PORT):
        print(f"打包工具已經開著了：{URL}")
        webbrowser.open(URL)
        return
    threading.Thread(target=Base.compute, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"打包工具：{URL}\n關掉這個視窗就會結束（打包中的也會停）")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.5, lambda: webbrowser.open(URL)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        JOB.cancel()


if __name__ == "__main__":
    main()
