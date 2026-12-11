"""做更新檔：程式本體（不含引擎、runtime、聲音），給「一鍵更新」用，也可以給別人手動解壓蓋過去。

    runtime\\python.exe -X utf8 scripts\\dev\\make_update.py            :: dist\\vcl-update-<新版本>.zip，版本自動往上加
    ... --with-extras    :: 另外放 ffmpeg 和 VC++ 執行元件（給 2026-12-11 以前的舊版手動更新用，約 60 MB）
    ... --version 2026.12.11 --out dist\\xxx.zip

發布：到 GitHub 建一個 Release，標籤 v<版本>，把 vcl-update-<版本>.zip 拖上去（檔名不能改）。
打包工具（打包工具.bat）的「發布更新」就是跑這個。
config.yaml 故意不放：對方的可能改過連接埠。新設定的預設值寫在 app/config.py 就好。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from app.update import REPO, VERSION_FILE, parse_version, read_version, safe_name  # noqa: E402

EXE = "變聲裊器.exe"
ITEMS = [EXE, "app", "rvc_bridge", "scripts", "main.py", "requirements.txt", "start.bat",
         "使用說明.txt", "疑難排解-給AI看.md"]


def next_version(current: str, today: str | None = None) -> str:
    """今天的日期；同一天做第二次就加 .2、.3。"""
    today = today or time.strftime("%Y.%m.%d")
    cur, day = parse_version(current), tuple(int(x) for x in today.split("."))
    today = ".".join(str(x) for x in day)
    if cur < day:
        return today
    if cur[:3] == day:
        return f"{today}.{(cur[3] if len(cur) > 3 else 1) + 1}"
    return ".".join(str(x) for x in (*cur[:3], (cur[3] if len(cur) > 3 else 1) + 1))   # 電腦日期往回跳：還是要比較新


def collect(root: Path, extras: bool = False) -> list[str]:
    out = []
    for item in ITEMS:
        p = root / item
        if p.is_file():
            out.append(item)
        elif p.is_dir():
            out += [f.relative_to(root).as_posix() for f in p.rglob("*") if f.is_file()]
        else:
            raise FileNotFoundError(f"缺少 {item}")
    out = [n for n in out if "__pycache__" not in n and not n.endswith(".pyc") and not n.startswith("scripts/dev/")]
    if extras:
        out += ["engines/ffmpeg/ffmpeg.exe", "engines/ffmpeg/LICENSE.txt"]
        for d in ("runtime", "engines/rvc/runtime"):
            out += sorted({f.relative_to(root).as_posix() for f in (root / d).glob("*140*.dll")})
    for n in out:
        if not safe_name(n):
            raise ValueError(f"這個檔案不能放進更新檔：{n}")
    return sorted(set(out))


def build_exe(root: Path) -> None:
    """launcher.cs 或圖示改過才重新編譯：exe 每編一次內容都不同，沒必要就不要讓對方的防毒再掃一次新檔案。"""
    exe = root / EXE
    srcs = [root / "launcher" / "launcher.cs", root / "assets" / "app.ico"]
    if exe.exists() and all(exe.stat().st_mtime >= s.stat().st_mtime for s in srcs):
        return
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    str(root / "scripts" / "build_launcher.ps1")], check=True)


def make(root: Path = ROOT, version: str | None = None, out: Path | None = None, extras: bool = False) -> dict:
    info = read_version(root)
    version = version or next_version(info["version"])
    if not parse_version(version):
        raise ValueError("版本要寫成 2026.12.11 這樣")
    build_exe(root)
    vf = root / VERSION_FILE
    old = vf.read_bytes()
    vf.write_text(json.dumps({"version": version, "base": info["base"]}) + "\n", encoding="utf-8")
    out = Path(out) if out else root / "dist" / f"vcl-update-{version}.zip"
    tmp = out.with_suffix(".tmp")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        hashes = {}
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            for name in collect(root, extras):
                data = (root / name).read_bytes()
                hashes[name] = hashlib.sha256(data).hexdigest()
                z.writestr(zipfile.ZipInfo.from_file(root / name, name), data, zipfile.ZIP_DEFLATED, 9)
            if not extras:          # 手動解壓的那種用不到，不要留在對方的資料夾裡
                z.writestr("update.json", json.dumps({"version": version, "base": info["base"], "files": hashes},
                                                     ensure_ascii=False, indent=1))
        tmp.replace(out)
    except BaseException:
        vf.write_bytes(old)                 # 沒做成就不要改版本
        tmp.unlink(missing_ok=True)
        raise
    return {"version": version, "path": str(out), "name": out.name, "size": out.stat().st_size, "files": len(hashes),
            "url": f"https://github.com/{REPO}/releases/new?tag=v{version}&title=v{version}"}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--version")
    ap.add_argument("--out")
    ap.add_argument("--with-extras", action="store_true")
    a = ap.parse_args()
    r = make(version=a.version, out=a.out, extras=a.with_extras)
    print(f"完成：{r['path']}（{r['size'] / 1048576:.1f} MB，{r['files']} 個檔案，版本 {r['version']}）\n發布：{r['url']}")
