"""RVC 即時變聲橋接伺服器。

用 RVC WebUI 自己的 Python 執行（它的套件 fairseq/faiss 等不需要裝進 voice-clone-live 的環境）：

    D:\\RVC\\runtime\\python.exe -I rvc_server.py --rvc-dir D:\\RVC

voice-clone-live 連到 127.0.0.1:9890，送 16 kHz 麥克風音訊區塊，收回變聲後的音訊。
推論、緩衝與 SOLA 交叉淡化照 RVC 官方 realtime_gui.py 的做法。
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import os
import shutil
import socket
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)  # -I 模式不會自動加入腳本所在資料夾

import numpy as np  # noqa: E402

from protocol import AUDIO, JSON, decode_audio, decode_json, recv_frame, send_audio, send_json  # noqa: E402

DEFAULTS = {
    "pitch": 0,            # 半音
    "formant": 0.0,        # 共振峰偏移（半音）
    "index_rate": 0.5,
    "f0method": "rmvpe",   # rmvpe | fcpe | pm
    "threshold": -60,      # dB，-60 = 關閉靜音門檻
    "rms_mix_rate": 0.0,   # 0 = 完全跟隨你的音量起伏，1 = 用模型自己的
    "block_time": 0.25,
    "crossfade_time": 0.05,
    "extra_time": 2.5,
    "out_sr": 0,           # 0 = 模型取樣率
}
HOT_KEYS = {"pitch", "formant", "index_rate", "f0method", "threshold", "rms_mix_rate"}
BUFFER_KEYS = {"block_time", "crossfade_time", "extra_time", "out_sr"}


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def _is_ascii(p: str) -> bool:
    return all(ord(c) < 128 for c in p)


def ascii_safe(path: str, rvc_dir: str) -> str:
    """faiss 在 Windows 讀不了含中文的路徑；必要時複製到純英文路徑。"""
    if not path or _is_ascii(path):
        return path
    candidates = [os.path.join(rvc_dir, "TEMP", "vcl"),
                  os.path.join(os.environ.get("PUBLIC", ""), "vcl_rvc"),
                  os.path.join(tempfile.gettempdir(), "vcl_rvc")]
    target_dir = next((d for d in candidates if d and _is_ascii(d)), None)
    if target_dir is None:
        raise RuntimeError(f"路徑含中文且找不到純英文的暫存位置：{path}")
    os.makedirs(target_dir, exist_ok=True)
    st = os.stat(path)
    tag = hashlib.sha1(f"{path}|{st.st_mtime}|{st.st_size}".encode("utf-8")).hexdigest()[:12]
    dst = os.path.join(target_dir, tag + os.path.splitext(path)[1])
    if not os.path.exists(dst):
        shutil.copyfile(path, dst)
        log(f"含中文路徑，已複製到 {dst}")
    return dst


class Engine:
    def __init__(self, rvc_dir: str, rvc_module=None, config=None):
        import torch

        self.torch = torch
        self.rvc_dir = rvc_dir
        if config is None:
            from configs.config import Config
            config = Config()
        self.config = config
        self.device = config.device
        if rvc_module is None:
            try:
                from infer import rtrvc as rvc_module            # 2025 之後的版本
            except ImportError:
                from tools import rvc_for_realtime as rvc_module  # 舊版
        self.rvc_mod = rvc_module
        self.rvc = None
        self.p = dict(DEFAULTS)
        self.pth = self.index = ""
        self.ready = False

    # ---------- 模型 ----------
    def load(self, params: dict) -> dict:
        torch = self.torch
        pth = params.get("pth") or ""
        if not os.path.isfile(pth):
            raise FileNotFoundError(f"找不到模型：{pth}")
        index = params.get("index") or ""
        if index and not os.path.isfile(index):
            raise FileNotFoundError(f"找不到索引：{index}")
        self.p.update({k: v for k, v in params.items() if k in DEFAULTS})
        if not index:
            self.p["index_rate"] = 0
        self.pth, self.index = ascii_safe(pth, self.rvc_dir), ascii_safe(index, self.rvc_dir)

        self.ready = False
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        t0 = time.perf_counter()
        new = self._make_rvc()
        if getattr(new, "net_g", None) is None or not hasattr(new, "tgt_sr"):
            raise RuntimeError("RVC 模型載入失敗，詳細錯誤請看 RVC 伺服器視窗")
        self.rvc = new
        self.setup_buffers()
        self.warmup()
        self.ready = True
        info = self.info()
        info["load_s"] = round(time.perf_counter() - t0, 2)
        log(f"已載入 {os.path.basename(pth)}（{self.rvc.tgt_sr} Hz，輸出 {self.sr} Hz，"
            f"區塊 {self.p['block_time']}s，{info['load_s']}s）")
        return info

    def _make_rvc(self):
        """不同版本的 RVC 建構子參數不同，依參數名稱對應。"""
        import multiprocessing as mp

        cls = self.rvc_mod.RVC
        values = {
            "key": self.p["pitch"], "formant": self.p["formant"],
            "pth_path": self.pth, "index_path": self.index, "index_rate": self.p["index_rate"],
            "n_cpu": max(1, (os.cpu_count() or 2) // 2), "inp_q": mp.Queue(), "opt_q": mp.Queue(),
            "config": self.config, "last_rvc": self.rvc,
        }
        names = [n for n in inspect.signature(cls.__init__).parameters if n != "self"]
        return cls(**{n: values[n] for n in names if n in values})

    def info(self) -> dict:
        return {"sr": self.sr, "model_sr": self.rvc.tgt_sr, "block_16k": self.block16,
                "block_time": self.block_frame / self.sr, "params": dict(self.p),
                "f0methods": ["rmvpe", "pm"] if self.legacy else ["rmvpe", "fcpe", "pm"]}  # 舊版沒有 fcpe

    # ---------- 緩衝（照 realtime_gui.start_vc）----------
    def setup_buffers(self):
        torch, dev = self.torch, self.device
        from torchaudio.transforms import Resample

        self.sr = int(self.p["out_sr"] or self.rvc.tgt_sr)
        zc = self.zc = self.sr // 100
        rnd = lambda t: int(np.round(t * self.sr / zc)) * zc  # noqa: E731
        self.block_frame = max(zc, rnd(self.p["block_time"]))
        self.block16 = 160 * self.block_frame // zc
        self.crossfade_frame = rnd(self.p["crossfade_time"])
        self.sola_buffer_frame = min(self.crossfade_frame, 4 * zc)
        self.sola_search_frame = zc
        self.extra_frame = rnd(self.p["extra_time"])
        total = self.extra_frame + self.crossfade_frame + self.sola_search_frame + self.block_frame
        self.input_wav = torch.zeros(total, device=dev, dtype=torch.float32)
        self.in16 = torch.zeros(160 * total // zc, device=dev, dtype=torch.float32)
        self.sola_buffer = torch.zeros(self.sola_buffer_frame, device=dev, dtype=torch.float32)
        self.sola_den_kernel = torch.ones(1, 1, self.sola_buffer_frame, device=dev, dtype=torch.float32)
        self.skip_head = self.extra_frame // zc
        self.return_length = (self.block_frame + self.sola_buffer_frame + self.sola_search_frame) // zc
        self.fade_in_window = torch.sin(0.5 * np.pi * torch.linspace(
            0.0, 1.0, steps=self.sola_buffer_frame, device=dev, dtype=torch.float32)) ** 2
        self.fade_out_window = 1 - self.fade_in_window
        # 舊版 tools/rvc_for_realtime.py（例如 RVC1006 整合包）：音高快取由呼叫端管理，照它自己的 gui_v1.py 準備
        self.legacy = "cache_pitch" in inspect.signature(self.rvc.infer).parameters
        if self.legacy:
            self.legacy_pitch = np.zeros(total // zc, dtype="int32")
            self.legacy_pitchf = np.zeros(total // zc, dtype="float64")
            self.valid_rate = 1 - (self.extra_frame - 1) / total
        # 我們收到的是 16 kHz，另外升到輸出取樣率給音量包絡用
        self.res_up = Resample(16000, self.sr, dtype=torch.float32).to(dev)
        self.res_out = (Resample(self.rvc.tgt_sr, self.sr, dtype=torch.float32).to(dev)
                        if self.rvc.tgt_sr != self.sr else None)
        self.reset()

    def reset(self):
        for t in (self.input_wav, self.in16, self.sola_buffer):
            t.zero_()
        for name in ("cache_pitch", "cache_pitchf"):
            if hasattr(self.rvc, name):
                getattr(self.rvc, name).zero_()
        if getattr(self, "legacy", False):
            self.legacy_pitch[:] = 0
            self.legacy_pitchf[:] = 0

    def warmup(self):
        x = np.zeros(self.block16, np.float32)
        for _ in range(2):
            self.process(x)
        self.reset()

    # ---------- 參數熱更新 ----------
    def set_params(self, params: dict) -> dict:
        changed_buffers = False
        for k, v in params.items():
            if k not in DEFAULTS or self.p.get(k) == v:
                continue
            if k == "index_rate" and not self.index:
                continue
            self.p[k] = v
            if k == "pitch":
                self.rvc.change_key(v)
            elif k == "formant" and hasattr(self.rvc, "change_formant"):
                self.rvc.change_formant(v)
            elif k == "index_rate":
                self.rvc.change_index_rate(v)
            elif k in BUFFER_KEYS:
                changed_buffers = True
        if changed_buffers and self.rvc is not None:
            self.setup_buffers()
        return self.info()

    # ---------- 每個區塊（照 realtime_gui.audio_callback）----------
    def process(self, x16: np.ndarray) -> np.ndarray:
        torch, F = self.torch, self.torch.nn.functional
        B16, bf, zc = self.block16, self.block_frame, self.zc
        x = np.zeros(B16, np.float32)
        x[: min(B16, len(x16))] = x16[:B16]
        if self.p["threshold"] > -60:  # 每 10 ms 一格，太小聲的直接靜音
            frames = x.reshape(-1, 160)
            db = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) + 1e-8)
            frames[db < self.p["threshold"]] = 0
        t = torch.from_numpy(x).to(self.device)
        self.in16[:-B16] = self.in16[B16:].clone()
        self.in16[-B16:] = t
        up = self.res_up(self.in16[-B16 - 320:])[2 * zc: 2 * zc + bf]
        self.input_wav[:-bf] = self.input_wav[bf:].clone()
        self.input_wav[-up.shape[0]:] = up

        if self.legacy:
            f0m = "rmvpe" if self.p["f0method"] == "fcpe" else self.p["f0method"]   # 舊版沒有 fcpe
            f0n = B16 + 800
            if f0m == "rmvpe":
                f0n = 5120 * ((f0n - 1) // 5120 + 1) - 160
            out = self.rvc.infer(self.in16, self.in16[-f0n:].cpu().numpy(), B16, self.valid_rate,
                                 self.legacy_pitch, self.legacy_pitchf, f0m)
            infer_wav = out[-(self.return_length * self.rvc.tgt_sr // 100):]
        else:
            infer_wav = self.rvc.infer(self.in16, B16, self.skip_head, self.return_length, self.p["f0method"])
        if self.res_out is not None:
            infer_wav = self.res_out(infer_wav)

        if self.p["rms_mix_rate"] < 1:  # 音量包絡跟隨輸入
            import librosa

            inp = self.input_wav[self.extra_frame:]
            rms1 = torch.from_numpy(librosa.feature.rms(
                y=inp[: infer_wav.shape[0]].cpu().numpy(), frame_length=4 * zc, hop_length=zc)).to(self.device)
            rms1 = F.interpolate(rms1.unsqueeze(0), size=infer_wav.shape[0] + 1,
                                 mode="linear", align_corners=True)[0, 0, :-1]
            rms2 = torch.from_numpy(librosa.feature.rms(
                y=infer_wav.cpu().numpy(), frame_length=4 * zc, hop_length=zc)).to(self.device)
            rms2 = F.interpolate(rms2.unsqueeze(0), size=infer_wav.shape[0] + 1,
                                 mode="linear", align_corners=True)[0, 0, :-1]
            rms2 = torch.clamp(rms2, min=1e-3)
            infer_wav = infer_wav * torch.pow(rms1 / rms2, 1.0 - self.p["rms_mix_rate"])

        # SOLA：在搜尋範圍內找跟上一塊尾巴最吻合的位置，再交叉淡化
        conv_input = infer_wav[None, None, : self.sola_buffer_frame + self.sola_search_frame]
        cor_nom = F.conv1d(conv_input, self.sola_buffer[None, None, :])
        cor_den = torch.sqrt(F.conv1d(conv_input ** 2, self.sola_den_kernel) + 1e-8)
        sola_offset = int(torch.argmax(cor_nom[0, 0] / cor_den[0, 0]))
        infer_wav = infer_wav[sola_offset:].clone()
        infer_wav[: self.sola_buffer_frame] *= self.fade_in_window
        infer_wav[: self.sola_buffer_frame] += self.sola_buffer * self.fade_out_window
        self.sola_buffer[:] = infer_wav[bf: bf + self.sola_buffer_frame]
        return infer_wav[:bf].float().cpu().numpy()


def handle_client(conn: socket.socket, engine: Engine):
    stats_t, stats_n = 0.0, 0
    if engine.ready:
        engine.reset()
    while True:
        kind, payload = recv_frame(conn)
        if kind == AUDIO:
            if not engine.ready:
                continue
            t0 = time.perf_counter()
            out = engine.process(decode_audio(payload))
            send_audio(conn, out)
            stats_t += time.perf_counter() - t0
            stats_n += 1
            if stats_n >= 20:
                ms = 1000 * stats_t / stats_n
                send_json(conn, {"event": "stats", "infer_ms": round(ms, 1),
                                 "budget_ms": round(1000 * engine.block_frame / engine.sr, 1)})
                stats_t, stats_n = 0.0, 0
        elif kind == JSON:
            msg = decode_json(payload)
            rid, cmd = msg.get("id"), msg.get("cmd")
            try:
                if cmd == "load":
                    result = engine.load(msg.get("params", {}))
                elif cmd == "set":
                    if engine.rvc is None:
                        raise RuntimeError("還沒載入模型")
                    result = engine.set_params(msg.get("params", {}))
                elif cmd == "reset":
                    if engine.rvc is not None:
                        engine.reset()
                    result = {}
                elif cmd == "ping":
                    result = {"ready": engine.ready, "pth": engine.pth}
                else:
                    raise ValueError(f"未知指令：{cmd}")
                send_json(conn, {"id": rid, "ok": True, "result": result})
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                send_json(conn, {"id": rid, "ok": False, "error": f"{e.__class__.__name__}: {e}"})


def serve(engine: Engine, host: str, port: int):
    """一次服務一個 voice-clone-live。新連線進來就關掉舊的
    （voice-clone-live 當掉或重開時，舊連線可能沒正常關閉）。"""
    import threading

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(4)
    log(f"RVC 橋接伺服器就緒：{host}:{port}（裝置 {engine.device}）")
    lock = threading.Lock()   # Engine 同一時間只給一個連線用
    current: list[socket.socket] = []

    def run(conn, addr):
        with lock:
            log(f"voice-clone-live 已連線 {addr}")
            try:
                handle_client(conn, engine)
            except (ConnectionError, OSError):
                log("連線結束")
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            finally:
                conn.close()

    while True:
        conn, addr = srv.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        for old in current:
            try:
                old.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            old.close()
        current[:] = [conn]
        threading.Thread(target=run, args=(conn, addr), daemon=True).start()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rvc-dir", required=True, help="RVC WebUI 資料夾")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9890)
    args = ap.parse_args()

    rvc_dir = os.path.abspath(args.rvc_dir)
    if not os.path.isdir(os.path.join(rvc_dir, "configs")):
        sys.exit(f"{rvc_dir} 看起來不是 RVC WebUI 資料夾（找不到 configs/）")
    os.chdir(rvc_dir)              # RVC 用相對路徑找 hubert / rmvpe 模型
    sys.path.insert(0, rvc_dir)
    sys.argv = [sys.argv[0]]       # RVC 的 Config 會解析命令列參數
    os.environ.setdefault("OMP_NUM_THREADS", "4")
    log("載入 RVC 環境…")
    serve(Engine(rvc_dir), args.host, args.port)


if __name__ == "__main__":
    main()
