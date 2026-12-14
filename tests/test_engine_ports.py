"""引擎連接埠（app/engines.pick_port）：被系統保留或佔用就換一個，有引擎在聽就沿用。"""
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import engines  # noqa: E402
from app.config import Config  # noqa: E402

HOST = "127.0.0.1"


def _held(listen: bool):
    """佔住一個連接埠。不 listen 的就像 Windows 保留給 Hyper-V 的：連不上、也綁不上。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if sys.platform == "win32":
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    s.bind((HOST, 0))
    if listen:
        s.listen(1)
    return s, s.getsockname()[1]


def test_free_port_is_kept():
    s, port = _held(listen=False)
    s.close()
    assert engines.pick_port(HOST, port) == port


def test_blocked_port_is_replaced():
    s, port = _held(listen=False)
    try:
        new = engines.pick_port(HOST, port)
        assert new != port and engines._bindable(HOST, new)
    finally:
        s.close()


def test_running_engine_is_reused():
    s, port = _held(listen=True)
    try:
        assert engines.pick_port(HOST, port) == port
    finally:
        s.close()


def test_build_engines_writes_new_ports_back(tmp_path):
    for name in ("gsv", "rvc"):
        (tmp_path / name / "runtime").mkdir(parents=True)
        (tmp_path / name / "runtime" / "python.exe").write_bytes(b"")
    a, pa = _held(listen=False)
    b, pb = _held(listen=False)
    try:
        cfg = Config()
        cfg.engines.gpt_sovits_dir, cfg.engines.rvc_dir = str(tmp_path / "gsv"), str(tmp_path / "rvc")
        cfg.tts.base_url = f"http://{HOST}:{pa}"
        cfg.rvc.port = pb
        out = engines.build_engines(cfg)
        gsv, rvc = out["gsv"], out["rvc"]
        assert gsv.port != pa and cfg.tts.base_url == f"http://{HOST}:{gsv.port}"
        assert gsv.args[gsv.args.index("-p") + 1] == str(gsv.port)
        assert rvc.port != pb and rvc.port == cfg.rvc.port
        assert rvc.args[rvc.args.index("--port") + 1] == str(rvc.port)
    finally:
        a.close()
        b.close()
