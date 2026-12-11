"""桌面程式的外殼：Edge 應用程式視窗、關掉視窗就結束、只開一份、沒有主控台時的紀錄檔與錯誤對話框。

- 介面開在 Edge 的應用程式模式（`--app`）：沒有網址列、工作列上有自己的圖示。用自己的設定檔資料夾
  （data\\webview），不跟使用者平常的 Edge 混在一起。找不到 Edge 才退回預設瀏覽器。
- 關掉視窗就結束程式，不在背景執行（使用者決定）。
- 視窗用標題（＝網頁的 <title>，APP_NAME）找：再開一次時把原本的拉到最前面，結束時關掉它。
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

APP_NAME = "變聲裊器"
EDGE_CLASS = "Chrome_WidgetWin_1"

_mutex = None      # 留著 handle，程式結束時 Windows 自己釋放


def _win() -> bool:
    return sys.platform == "win32"


# ================= 錯誤對話框、紀錄檔 =================
def message_box(text: str, error: bool = True) -> None:
    """沒有主控台時（雙擊 exe 打開），使用者只看得到這個。"""
    if not _win():
        print(text)
        return
    flags = (0x10 if error else 0x40) | 0x10000 | 0x40000   # 圖示 | MB_SETFOREGROUND | MB_TOPMOST
    ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, flags)


def redirect_output(log_dir: str | Path = "logs") -> Path:
    """pythonw 沒有 stdout / stderr（是 None），print 和 uvicorn 的紀錄改寫進 logs\\app.log。
    上一次的留成 app.prev.log（當掉之後再開，還看得到上次的原因）。"""
    d = Path(log_dir)
    d.mkdir(parents=True, exist_ok=True)
    log = d / "app.log"
    try:
        if log.exists():
            os.replace(log, d / "app.prev.log")
    except OSError:
        pass
    f = open(log, "w", encoding="utf-8", errors="replace", buffering=1)  # noqa: SIM115 — 整個程式都在用
    sys.stdout = sys.stderr = f
    try:
        import faulthandler
        faulthandler.enable(f)
    except Exception:  # noqa: BLE001
        pass
    return log


# ================= 只開一份 =================
def single_instance(port: int) -> bool:
    """第一份回傳 True。已經有一份在啟動或執行中（連接埠可能還沒開）就回傳 False。"""
    global _mutex
    if not _win():
        return True
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.restype = ctypes.c_void_p
    # 第一份「擁有」它：那個行程一結束（不管怎麼結束）Windows 就放開，等著的那份 take_over() 拿得到
    _mutex = k32.CreateMutexW(None, True, f"Local\\VoiceCloneLive-{port}")
    return k32.GetLastError() != 183          # ERROR_ALREADY_EXISTS


def take_over(wait_ms: int = 0) -> bool:
    """single_instance() 是 False 之後用：原本那份已經結束（mutex 被放開）就接手變成第一份。"""
    if not _win() or not _mutex:
        return False
    k32 = ctypes.windll.kernel32
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.WaitForSingleObject.restype = ctypes.c_uint32
    return k32.WaitForSingleObject(_mutex, wait_ms) in (0, 0x80)   # WAIT_OBJECT_0 / WAIT_ABANDONED


def port_free(host: str, port: int) -> bool:
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


# ================= 視窗 =================
def find_windows(title: str = APP_NAME) -> list[int]:
    """標題完全一樣的 Edge 視窗（一般的瀏覽器分頁標題後面會多「- Microsoft Edge」，不會找到）。"""
    if not _win():
        return []
    u32 = ctypes.windll.user32
    found: list[int] = []
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(hwnd, _):
        if not u32.IsWindowVisible(hwnd):
            return True
        n = u32.GetWindowTextLengthW(hwnd)
        if n != len(title):
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        u32.GetWindowTextW(hwnd, buf, n + 1)
        cls = ctypes.create_unicode_buffer(64)
        u32.GetClassNameW(hwnd, cls, 64)
        if buf.value == title and cls.value == EDGE_CLASS:
            found.append(hwnd)
        return True

    u32.EnumWindows(proto(cb), 0)
    return found


def focus_window(title: str = APP_NAME) -> bool:
    hwnds = find_windows(title)
    if not hwnds:
        return False
    u32 = ctypes.windll.user32
    h = hwnds[0]
    u32.ShowWindow(h, 9 if u32.IsIconic(h) else 5)      # SW_RESTORE / SW_SHOW
    u32.SetForegroundWindow(h)
    return True


def close_windows(title: str = APP_NAME) -> None:
    for h in find_windows(title):
        ctypes.windll.user32.PostMessageW(h, 0x0010, 0, 0)   # WM_CLOSE


def find_edge() -> Path | None:
    cands = []
    if _win():
        try:
            import winreg
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe") as k:
                        cands.append(winreg.QueryValue(k, None))
                except OSError:
                    pass
        except ImportError:
            pass
        for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            if os.environ.get(env):
                cands.append(os.path.join(os.environ[env], r"Microsoft\Edge\Application\msedge.exe"))
    for c in cands:
        if c and Path(c).is_file():
            return Path(c)
    return None


def _window_box() -> tuple[int, int, int, int]:
    """視窗大小與位置：螢幕工作區的九成左右，最大 1400×920，置中。"""
    w, h, x0, y0 = 1366, 860, 0, 0
    if _win():
        class RECT(ctypes.Structure):
            _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]
        r = RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0):   # SPI_GETWORKAREA
            w, h, x0, y0 = r.r - r.l, r.b - r.t, r.l, r.t
    ww, wh = min(1400, int(w * 0.9)), min(920, int(h * 0.92))
    return ww, wh, x0 + (w - ww) // 2, y0 + (h - wh) // 2


def open_window(url: str, profile_dir: str | Path = "data/webview") -> None:
    """已經開著就拉到最前面；沒有就用 Edge 應用程式模式開一個。"""
    if focus_window():
        return
    edge = find_edge()
    if edge is None:
        import webbrowser
        webbrowser.open(url)
        return
    w, h, x, y = _window_box()
    args = [str(edge), f"--app={url}", f"--user-data-dir={Path(profile_dir).resolve()}",
            "--no-first-run", "--no-default-browser-check", "--hide-crash-restore-bubble",
            # 不裝擴充功能、不背景下載元件：獨立的設定檔不然會長到 400 MB
            "--disable-extensions", "--disable-component-extensions-with-background-pages",
            "--disable-component-update", "--disable-background-networking", "--disable-sync",
            "--disable-features=Translate,msEdgeSidebarV2,msShoppingTrigger,msEdgeCopilotSidebar",
            f"--window-size={w},{h}", f"--window-position={x},{y}"]
    try:
        subprocess.Popen(args, close_fds=True, stdin=subprocess.DEVNULL,  # noqa: S603 — 固定的程式與參數
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        print(f"[視窗] 開不了 Edge（{e}），改用預設瀏覽器", flush=True)
        import webbrowser
        webbrowser.open(url)


def open_when_ready(url: str, ready, timeout: float = 120) -> None:
    """等網頁伺服器好了才開視窗（不然 Edge 會先顯示「無法連上」）。`ready()` 回傳 True 就開。"""
    def run():
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if ready():
                open_window(url)
                return
            time.sleep(0.25)
    threading.Thread(target=run, daemon=True, name="open-window").start()


# ================= 關掉視窗就結束 =================
def watch_window_closed(clients, on_closed, quitting, grace: float = 5.0) -> None:
    """介面全部關掉（WebSocket 連線數變成 0、而且維持 grace 秒）就呼叫 on_closed()。
    重新整理、斷線重連（前端 1.2 秒後重連）只會短暫變成 0，不算關掉。還沒連上過之前不算。"""
    def run():
        had, empty_since = False, None
        while not quitting():
            if len(clients):
                had, empty_since = True, None
            elif had:
                empty_since = empty_since or time.monotonic()
                if time.monotonic() - empty_since >= grace:
                    on_closed()
                    return
            time.sleep(0.5)
    threading.Thread(target=run, daemon=True, name="window-watch").start()
