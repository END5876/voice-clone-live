"""換檔程式：app/update.py 把它複製到 data/update 執行。等主程式結束 → 換檔 → 打開新版 → 開不起來就換回舊的。

只能用標準函式庫，不能 import app（換檔時 app 資料夾正在變）。要做什麼寫在旁邊的 job.json。
"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "變聲裊器"
_log = None


def log(text: str) -> None:
    if _log:
        _log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
        _log.flush()


def message_box(text: str) -> None:
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, text, NAME, 0x10 | 0x10000 | 0x40000)


def wait_exit(pid: int, timeout: float = 60) -> bool:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k32.OpenProcess(0x00100000, False, pid)         # SYNCHRONIZE
    if not h:
        return True                                     # 已經結束了
    try:
        return k32.WaitForSingleObject(h, int(timeout * 1000)) == 0
    finally:
        k32.CloseHandle(h)


def put(src: Path, dst: Path, tries: int = 20) -> None:
    """把 src 放到 dst（換掉原本的）。檔案剛好被防毒掃描、還沒放開就等一下再試。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                # 正在使用中的 .dll／.exe 不能蓋掉，但可以改名讓開
                aside = dst.with_name(dst.name + f".old{os.getpid()}")
                os.replace(dst, aside)
                try:
                    os.replace(src, dst)
                except OSError:
                    os.replace(aside, dst)
                    raise
                return
            time.sleep(0.25)


def swap(root: Path, new: Path, backup: Path, files: list[str]) -> list[tuple[str, bool]]:
    """全部換成新的；中途失敗就全部換回去再丟例外。回傳 [(檔名, 原本有沒有)]。"""
    for name in files:                                  # 先全部備份好再動手
        if (root / name).exists():
            (backup / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / name, backup / name)
    done: list[tuple[str, bool]] = []
    try:
        for name in files:
            put(new / name, root / name)
            done.append((name, (backup / name).exists()))
    except OSError:
        rollback(root, backup, done)
        raise
    return done


def rollback(root: Path, backup: Path, done: list[tuple[str, bool]]) -> None:
    for name, existed in reversed(done):
        try:
            if existed:
                put(backup / name, root / name)
            else:
                (root / name).unlink(missing_ok=True)
        except OSError as e:
            log(f"換回 {name} 失敗：{e}")


def launch(root: Path, argv: list[str]) -> subprocess.Popen:
    env = dict(os.environ)
    return subprocess.Popen([sys.executable, "-X", "utf8", "main.py", *argv], cwd=root, env=env,  # noqa: S603
                            stdin=subprocess.DEVNULL, close_fds=True)


def healthy(proc, url: str, version: str, timeout: float = 120) -> bool:
    """新版開起來了沒：介面連得上、版本是新的。程式自己正常結束（使用者馬上關掉）也算。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with opener.open(url + "/api/state", timeout=2) as r:
                if json.loads(r.read()).get("update", {}).get("version") == version:
                    return True
        except Exception:  # noqa: BLE001 — 還沒開好
            pass
        code = proc.poll()
        if code is not None:
            return code == 0
        time.sleep(0.5)
    return False


def run(job: dict, here: Path = HERE) -> bool:
    root, files = Path(job["root"]), job["files"]
    new, backup = here / "new", here / "backup"
    log(f"更新到 {job['version']}（{len(files)} 個檔案）")
    if not wait_exit(job["pid"]):
        log("原本的程式 60 秒還沒結束，放棄")
        message_box("更新沒有成功：原本的程式沒辦法關掉。\n\n請重新開機，再打開一次按「更新」。")
        return False
    time.sleep(0.5)
    try:
        done = swap(root, new, backup, files)
    except OSError as e:
        log(f"換檔失敗，已換回：{e}")
        launch(root, job["argv"])
        message_box("更新沒有成功，已經換回原本的版本，可以繼續用。\n\n"
                    f"原因：{e}\n\n可能是防毒軟體擋住了，過一下再試一次。")
        return False
    log("換好了，打開新版")
    proc = launch(root, job["argv"])
    if healthy(proc, job["url"], job["version"]):
        log("完成")
        return True
    log(f"新版開不起來（結束代碼 {proc.poll()}），換回舊版")
    if proc.poll() is None:
        proc.kill()
        proc.wait(10)
    time.sleep(1)
    rollback(root, backup, done)
    launch(root, job["argv"])
    message_box("新版打不開，已經自動換回原本的版本，可以繼續用。\n\n請把 logs 資料夾傳給提供程式的人。")
    return False


def main() -> None:
    global _log
    job = json.loads((HERE / "job.json").read_text(encoding="utf-8"))
    logs = Path(job["root"]) / "logs"
    logs.mkdir(exist_ok=True)
    _log = open(logs / "update.log", "a", encoding="utf-8")  # noqa: SIM115
    try:
        run(job)
    except Exception as e:  # noqa: BLE001
        log(f"出錯：{e!r}")
        message_box(f"更新時出錯了：{e}\n\n請重新打開變聲裊器；打不開的話，把 logs 資料夾傳給提供程式的人。")
    finally:
        shutil.rmtree(HERE, ignore_errors=True)


if __name__ == "__main__":
    main()
