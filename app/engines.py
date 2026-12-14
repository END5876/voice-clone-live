"""自動啟動 engines/ 底下的 GPT-SoVITS 與 RVC 橋接伺服器。

兩者各用自己資料夾裡的 runtime\\python.exe（可攜版 Python），維持環境隔離。
子行程放進 Windows Job Object：主程式不管怎麼結束（含直接關掉視窗），子行程都會跟著結束，不會一直佔著顯卡。
連接埠已經有人在聽（例如你手動開了 .bat）就直接沿用，不重複啟動。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent


def port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _bindable(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_port(host: str, port: int) -> int:
    """設定的連接埠能用（或已經有引擎在聽，例如手動開的 .bat）就照用；
    不能用就請系統給一個空的。Windows 會把一段連接埠保留給 Hyper-V／WSL（每次開機範圍可能不同），
    綁上去會出現 WinError 10013「存取權限不足」。"""
    if port_open(host, port) or _bindable(host, port):
        return port
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, 0))
        new = s.getsockname()[1]
    finally:
        s.close()
    print(f"[引擎] 連接埠 {port} 被系統保留或佔用，改用 {new}", flush=True)
    return new


class _Job:
    """Windows Job Object：關閉 handle（主程式結束）時一併結束裡面所有行程。"""

    def __init__(self):
        self.handle = None
        if sys.platform != "win32":
            return
        import ctypes
        from ctypes import wintypes

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount",
                                                         "OtherOperationCount", "ReadTransferCount",
                                                         "WriteTransferCount", "OtherTransferCount")]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self._k32 = k32
        h = k32.CreateJobObjectW(None, None)
        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if h and k32.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):
            self.handle = h

    def add(self, proc: subprocess.Popen):
        if self.handle:
            self._k32.AssignProcessToJobObject(self.handle, int(proc._handle))  # noqa: SLF001


_job = None


def _get_job() -> _Job:
    global _job
    if _job is None:
        _job = _Job()
    return _job


class Engine:
    def __init__(self, key: str, label: str, folder: Path, args: list[str], host: str, port: int,
                 bat: str, extra_path: Path | None = None):
        self.key, self.label, self.folder = key, label, folder
        self.python = folder / "runtime" / "python.exe"
        self.args, self.host, self.port, self.bat = args, host, port, bat
        self.extra_path = extra_path
        self.half = True        # 只給 GPT-SoVITS：GTX 16 系列 main.py 會改成 False（app/gpu.py）
        self.log_path = ROOT / "logs" / f"{key}.log"
        self.proc: subprocess.Popen | None = None

    @property
    def installed(self) -> bool:
        return self.python.exists()

    @property
    def ready(self) -> bool:
        return port_open(self.host, self.port)

    def start(self) -> bool:
        """啟動；已經在跑（自己開的或外部的）就不動。回傳是否真的新開了行程。"""
        if self.ready or (self.proc and self.proc.poll() is None):
            return False
        if not self.installed:
            raise RuntimeError(f"找不到 {self.label}（{self.python}）。"
                               f"engines 資料夾不完整，請重新解壓整包，或手動執行 scripts\\{self.bat}")
        if self.key == "gpt-sovits":
            reset_gsv_config(self.folder, half=self.half)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "w", encoding="utf-8", errors="replace")  # noqa: SIM115
        env = dict(os.environ)
        if self.extra_path:
            env["PATH"] = str(self.extra_path) + os.pathsep + env.get("PATH", "")
        flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
        # -I：不受使用者電腦上其他 Python 設定影響；-X utf8：中文輸出不會因為主控台編碼崩潰
        self.proc = subprocess.Popen([str(self.python), "-I", "-X", "utf8", *self.args], cwd=self.folder,
                                     stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     env=env, creationflags=flags)
        log.close()
        _get_job().add(self.proc)
        return True

    def wait_ready(self, timeout: float):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.ready:
                return
            if self.proc and self.proc.poll() is not None:
                raise RuntimeError(f"{self.label} 啟動失敗。{self._tail_hint()}")
            time.sleep(0.5)
        raise RuntimeError(f"{self.label} 超過 {int(timeout)} 秒還沒好。{self._tail_hint()}")

    def _tail_hint(self) -> str:
        try:
            lines = [ln.strip() for ln in self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                     if ln.strip()]
        except OSError:
            lines = []
        last = lines[-1][:200] if lines else ""
        return f"最後一行：{last}（完整紀錄在 logs\\{self.log_path.name}）" if last else \
            f"完整紀錄在 logs\\{self.log_path.name}"

    def stop(self):
        if self.proc and self.proc.poll() is None:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)],
                               capture_output=True, check=False, creationflags=0x08000000)  # 不閃黑色視窗
            else:
                self.proc.terminate()
        self.proc = None


GSV_BASE = {"t2s_weights_path": "GPT_SoVITS/pretrained_models/s1v3.ckpt",
            "vits_weights_path": "GPT_SoVITS/pretrained_models/v2Pro/s2Gv2Pro.pth"}
GSV_VERSION = "v2Pro"


def reset_gsv_config(folder: Path, half: bool = True):
    """GPT-SoVITS 換權重時會把絕對路徑寫回設定檔；啟動前改回內建底模，整包搬到別台電腦才乾淨。
    各聲音的權重由 voice-clone-live 在選聲音時載入，不靠這個檔。只改 custom 區段。
    half：半精度；GTX 16 系列要 False（app/gpu.needs_fp32）。"""
    cfg = folder / "GPT_SoVITS" / "configs" / "tts_infer.yaml"
    if not cfg.exists():
        return
    lines = cfg.read_text(encoding="utf-8").splitlines()
    out, in_custom = [], False
    for ln in lines:
        if ln and not ln.startswith(" "):
            in_custom = ln.startswith("custom:")
        key = ln.strip().split(":", 1)[0]
        if in_custom and key in GSV_BASE and (folder / GSV_BASE[key]).exists():
            ln = f"  {key}: {GSV_BASE[key]}"
        elif in_custom and key == "is_half":
            ln = f"  is_half: {str(half).lower()}"
        elif in_custom and key == "version" and all((folder / p).exists() for p in GSV_BASE.values()):
            # 官方 RTX 50 整合包出廠是 v2（指向沒帶的 gsv-v2final-pretrained）；跟上面的 v2Pro 底模配成一套
            ln = f"  version: {GSV_VERSION}"
        out.append(ln)
    cfg.write_text("\n".join(out) + "\n", encoding="utf-8")


def clone_installed(cfg) -> bool:
    """有沒有語音克隆。「只有即時變聲」的打包版沒有 engines/gpt-sovits，這時介面只留即時變聲。
    之後把 engines/gpt-sovits（和 models/whisper）複製進來，重開就會有語音克隆。
    不自動啟動引擎（自己開 .bat 的開發環境）時不判斷，一律當作有。"""
    if not cfg.engines.autostart:
        return True
    return ((ROOT / cfg.engines.gpt_sovits_dir).resolve() / "runtime" / "python.exe").exists()


def build_engines(cfg) -> dict[str, Engine]:
    """依設定建立兩個引擎；資料夾不存在（開發時沒複製 engines）就不建立，改回手動 .bat 的流程。
    連接埠不能用時改用別的，並寫回 cfg（要在建立 TTSClient／RVCClient 之前呼叫）。"""
    if not cfg.engines.autostart:
        return {}
    out = {}
    gsv_dir = (ROOT / cfg.engines.gpt_sovits_dir).resolve()
    u = urlparse(cfg.tts.base_url)
    gsv_host = u.hostname or "127.0.0.1"
    gsv = Engine("gpt-sovits", "GPT-SoVITS", gsv_dir, [], gsv_host, u.port or 9880, "start_tts_server.bat")
    if gsv.installed:
        gsv.port = pick_port(gsv_host, gsv.port)
        cfg.tts.base_url = f"{u.scheme or 'http'}://{gsv_host}:{gsv.port}"
        gsv.args = ["api_v2.py", "-a", gsv_host, "-p", str(gsv.port), "-c", "GPT_SoVITS/configs/tts_infer.yaml"]
        out["gsv"] = gsv
    rvc_dir = (ROOT / cfg.engines.rvc_dir).resolve()
    if (rvc_dir / "runtime" / "python.exe").exists():
        cfg.rvc.port = pick_port(cfg.rvc.host, cfg.rvc.port)
    rvc = Engine("rvc", "RVC", rvc_dir,
                 [str(ROOT / "rvc_bridge" / "rvc_server.py"), "--rvc-dir", str(rvc_dir),
                  "--host", cfg.rvc.host, "--port", str(cfg.rvc.port)],
                 cfg.rvc.host, cfg.rvc.port, "start_rvc_server.bat", extra_path=rvc_dir / "runtime")
    if rvc.installed:
        out["rvc"] = rvc
    return out
