"""音效板「從網址新增」：用 yt-dlp 把影片的聲音下載下來。

yt-dlp.exe（官方單一執行檔）放在 engines\\yt-dlp\\；YouTube 要 JS 執行環境才解得開，deno.exe 放同一個資料夾。
兩個都由 scripts\\get_ytdlp.ps1 下載。只下載原始音軌（不轉檔、不需要 ffmpeg），解碼交給 RVC 橋接伺服器（av）。
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
from pathlib import Path

TOOL_DIR = Path("engines") / "yt-dlp"
MAX_DURATION_S = 3 * 3600        # 超過 3 小時的影片不下載（只取一段也一樣，要整個抓下來）
MAX_FILESIZE = "500M"
TIMEOUT_S = 20 * 60
URL_RE = re.compile(r"^https?://[^\s/$.?#][^\s]*$", re.I)


class DownloadError(RuntimeError):
    pass


def exe(tool_dir: Path = TOOL_DIR) -> Path | None:
    p = Path(tool_dir) / "yt-dlp.exe"
    return p if p.is_file() else None


def is_url(s: str) -> bool:
    return bool(URL_RE.match((s or "").strip()))


# yt-dlp 的英文錯誤 → 使用者看得懂、知道怎麼辦的說法（照順序比對，先比對到的用）
_ERRORS = [
    (r"Unsupported URL|is not a valid URL", "這個網址不支援，貼影片頁面本身的網址再試"),
    (r"confirm you.?re not a bot", "網站暫時擋下了下載，過一陣子再試"),
    (r"Sign in to confirm your age|age.restricted|inappropriate for some users", "這部影片有年齡限制，要登入才能看，沒辦法下載"),
    (r"Private video|members.only|Join this channel", "這部影片不公開（私人或會員限定），沒辦法下載"),
    (r"Requested format is not available|No video formats found", "這個網址找不到可以下載的聲音"),
    (r"unavailable|not available|has been removed|does not exist|HTTP Error 404", "找不到這部影片，可能已經刪除或有地區限制"),
    (r"live event will begin|Premieres in", "這部影片還沒開始播，等播完再試"),
    (r"getaddrinfo|Unable to download webpage|timed out|Connection|ssl|Temporary failure", "連不上網路或網站，確認網路正常再試"),
    (r"larger than max-filesize", "檔案太大（上限 500 MB），換一部短一點的影片"),
]


def explain(lines: list[str]) -> str:
    # 只看 ERROR 和「檔案太大」那行（不是 ERROR 開頭）；WARNING 裡常有 not available 之類的字，不能拿來比
    text = "\n".join(ln for ln in lines if ln.startswith("ERROR") or "max-filesize" in ln)
    for pat, msg in _ERRORS:
        if re.search(pat, text, re.I):
            return msg
    err = next((ln for ln in reversed(lines) if ln.startswith("ERROR")), "")
    err = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)?([\w-]+:\s*)?", "", err).strip()
    return f"下載失敗：{err[:160]}" if err else "下載失敗，詳細原因請看 logs 資料夾裡的紀錄"


CACHE_DIR = Path("data") / "ytdl-cache"   # yt-dlp 與 deno 的快取放在專案資料夾裡，不寫到 %LOCALAPPDATA%


def _hidden() -> dict:
    env = dict(os.environ, DENO_DIR=str((CACHE_DIR / "deno").resolve()), DENO_NO_UPDATE_CHECK="1")
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0), "env": env}


def _args(tool: Path, url: str, work: Path) -> list[str]:
    a = [str(tool), "--ignore-config", "--cache-dir", str((CACHE_DIR / "yt-dlp").resolve()), "--no-playlist", "--no-mtime", "--no-part", "--newline", "--progress",
         "--encoding", "utf-8", "-f", "bestaudio/best", "--max-filesize", MAX_FILESIZE,
         "-P", str(work.resolve()), "-o", "input.%(ext)s", "--no-simulate",
         "--print", "before_dl:META %(duration)s|%(is_live)s|%(title)s",
         "--print", "after_move:FILE %(filepath)s",
         "--progress-template", "download:PROG %(progress._percent_str)s"]
    deno = tool.parent / "deno.exe"
    if deno.is_file():
        a += ["--js-runtimes", f"deno:{deno.resolve()}"]
    return a + ["--", url]


def _run(tool: Path, url: str, work: Path, on_progress, log) -> tuple[Path | None, str, float | None, list[str]]:
    p = subprocess.Popen(_args(tool, url, work), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace", **_hidden())
    timer = threading.Timer(TIMEOUT_S, p.kill)
    timer.start()
    path, title, duration, lines, abort = None, "", None, [], ""
    try:
        for raw in p.stdout:
            ln = raw.strip()
            if not ln:
                continue
            if ln.startswith("PROG "):
                m = re.search(r"([\d.]+)%", ln)
                if m and on_progress:
                    on_progress(float(m.group(1)))
                continue
            if ln.startswith("META "):
                dur, live, title = (ln[5:].split("|", 2) + ["", ""])[:3]
                try:
                    duration = float(dur)
                except ValueError:
                    duration = None
                if live == "True":
                    abort = "直播中的影片不能下載，等直播結束再試"
                elif duration and duration > MAX_DURATION_S:
                    abort = f"影片太長（{duration / 3600:.1f} 小時），最多 {MAX_DURATION_S // 3600} 小時"
                if abort:
                    p.kill()
                    break
                continue
            if ln.startswith("FILE "):
                path = Path(ln[5:])
                continue
            lines.append(ln)
            if log and ln.startswith(("ERROR", "WARNING")):
                log(ln)
        p.wait()
    finally:
        timer.cancel()
        if p.poll() is None:
            p.kill()
    if abort:
        raise DownloadError(abort)
    return (path if path and path.is_file() else None), title, duration, lines


def update(tool: Path) -> bool:
    """yt-dlp 常常要跟著網站改版更新；下載失敗時試著自動更新一次，有更新回傳 True。"""
    try:
        r = subprocess.run([str(tool), "-U"], capture_output=True, encoding="utf-8", errors="replace",
                           timeout=120, stdin=subprocess.DEVNULL, **_hidden())
    except Exception:  # noqa: BLE001
        return False
    return "Updated yt-dlp to" in (r.stdout + r.stderr)


def download(url: str, work: Path, on_progress=None, log=None, tool: Path | None = None) -> tuple[Path, str, float | None]:
    """下載到 work 資料夾，回傳（檔案路徑、影片標題、長度秒數）。失敗丟 DownloadError（訊息是給使用者看的）。"""
    url = (url or "").strip()
    if not is_url(url):
        raise DownloadError("這不是網址，貼 http 開頭的影片網址")
    tool = tool or exe()
    if tool is None:
        raise DownloadError("缺少下載工具（engines\\yt-dlp\\yt-dlp.exe），把整包重新解壓一次")
    work.mkdir(parents=True, exist_ok=True)
    path, title, duration, lines = _run(tool, url, work, on_progress, log)
    if path is None:
        msg = explain(lines)
        if msg.startswith("下載失敗") and update(tool):         # 不認得的錯誤：多半是網站改版，更新後再試一次
            if log:
                log("下載工具已自動更新，再試一次")
            path, title, duration, lines = _run(tool, url, work, on_progress, log)
            msg = explain(lines)
        if path is None:
            raise DownloadError(msg)
    return path, title.strip() or path.stem, duration
