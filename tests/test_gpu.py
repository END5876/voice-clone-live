"""顯示卡檢查（app/gpu.py）：nvidia-smi 解析、引擎的 CUDA 版本、GTX 16 全精度、驅動太舊的提示。"""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import gpu  # noqa: E402


def fake_run(out: str, code: int = 0, fail_cc: bool = False):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if fail_cc and "compute_cap" in cmd[1]:
            return subprocess.CompletedProcess(cmd, 2, "", "Field \"compute_cap\" is not a valid field")
        return subprocess.CompletedProcess(cmd, code, out, "")
    run.calls = calls
    return run


def test_query_parses_first_gpu():
    g = gpu.query(fake_run("NVIDIA GeForce RTX 4070 SUPER, 621.01, 8.9\nNVIDIA GeForce GTX 1660, 621.01, 7.5\n"))
    assert g == {"name": "NVIDIA GeForce RTX 4070 SUPER", "driver": "621.01", "cc": 8.9}


def test_query_old_driver_without_compute_cap():
    run = fake_run("NVIDIA GeForce GTX 1660 Ti, 456.71\n", fail_cc=True)
    assert gpu.query(run) == {"name": "NVIDIA GeForce GTX 1660 Ti", "driver": "456.71", "cc": None}
    assert len(run.calls) == 2


def test_query_no_nvidia():
    def missing(cmd, **kw):
        raise FileNotFoundError(cmd[0])
    assert gpu.query(missing) is None
    assert gpu.query(fake_run("", code=9)) is None     # 有 nvidia-smi 但沒有顯示卡／驅動壞了


def test_engine_cuda_reads_torch_version(tmp_path):
    def make(name, text):
        p = tmp_path / name / "runtime" / "Lib" / "site-packages" / "torch" / "version.py"
        p.parent.mkdir(parents=True)
        p.write_text(text, encoding="utf-8")
        return tmp_path / name
    old = make("rvc", "__version__ = '2.0.0+cu118'\ndebug = False\ncuda = '11.8'\n")
    new = make("gsv", "from typing import Optional\n__version__ = '2.7.1+cu128'\ncuda: Optional[str] = '12.8'\nhip = None\n")
    assert gpu.engine_cuda(old) == "11.8"
    assert gpu.engine_cuda(old, new) == "12.8"
    assert gpu.engine_cuda(tmp_path / "nothing") is None


def test_needs_fp32_only_gtx16():
    assert gpu.needs_fp32({"name": "NVIDIA GeForce GTX 1660 SUPER", "cc": 7.5})
    assert gpu.needs_fp32({"name": "NVIDIA GeForce GTX 1650", "cc": None})
    assert not gpu.needs_fp32({"name": "NVIDIA GeForce RTX 2060", "cc": 7.5})
    assert not gpu.needs_fp32({"name": "NVIDIA GeForce RTX 4070 SUPER", "cc": 8.9})
    assert not gpu.needs_fp32({"name": "NVIDIA GeForce RTX 5060 Ti", "cc": 12.0})  # 名稱有 60 但不是 16xx
    assert not gpu.needs_fp32(None)


def test_check_results():
    ok = gpu.check({"name": "NVIDIA GeForce RTX 4070 SUPER", "driver": "621.01", "cc": 8.9}, "12.8")
    assert ok["problem"] == "" and ok["fp16"] and ok["text"] == ""

    old = gpu.check({"name": "NVIDIA GeForce RTX 3060", "driver": "560.94", "cc": 8.6}, "12.8")
    assert old["problem"] == "old_driver" and old["need"] == "570.65"
    assert "560.94" in old["text"] and "570.65" in old["text"] and "驅動" in old["text"]
    # 版本號要用數字比，不是字串比（"1000.1" > "999.9"）
    assert gpu.check({"name": "RTX", "driver": "1000.10", "cc": 8.6}, "12.8")["problem"] == ""
    # 舊的 cu118 引擎：同樣的驅動沒問題
    assert gpu.check({"name": "NVIDIA GeForce RTX 3060", "driver": "560.94", "cc": 8.6}, "11.8")["problem"] == ""
    # 不知道引擎的 CUDA（開發環境、手動開引擎）：不檢查驅動
    assert gpu.check({"name": "NVIDIA GeForce RTX 3060", "driver": "400.00", "cc": 8.6}, None)["problem"] == ""

    gtx16 = gpu.check({"name": "NVIDIA GeForce GTX 1660 Ti", "driver": "580.88", "cc": 7.5}, "12.8")
    assert gtx16["problem"] == "" and not gtx16["fp16"]

    pascal = gpu.check({"name": "NVIDIA GeForce GTX 1080", "driver": "580.88", "cc": 6.1}, "12.8")
    assert pascal["problem"] == "old_gpu" and "GTX 1080" in pascal["text"]

    none = gpu.check(None, "12.8")
    assert none["problem"] == "no_gpu" and "NVIDIA" in none["text"]


def test_reset_gsv_config_sets_half(tmp_path):
    from app.engines import reset_gsv_config
    cfg = tmp_path / "GPT_SoVITS" / "configs" / "tts_infer.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("custom:\n  device: cuda\n  is_half: true\nv2:\n  is_half: true\n", encoding="utf-8")
    reset_gsv_config(tmp_path, half=False)
    s = cfg.read_text(encoding="utf-8")
    assert "custom:\n  device: cuda\n  is_half: false\nv2:\n  is_half: true\n" == s   # 只改 custom
    reset_gsv_config(tmp_path)
    assert "custom:\n  device: cuda\n  is_half: true\n" in cfg.read_text(encoding="utf-8")


def test_reset_gsv_config_fixes_nvidia50_package(tmp_path):
    """官方 RTX 50 整合包出廠的 custom 是 v2 + gsv-v2final-pretrained（我們沒帶），要改回 v2Pro 底模。"""
    from app.engines import GSV_BASE, reset_gsv_config
    for rel in GSV_BASE.values():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"x")
    cfg = tmp_path / "GPT_SoVITS" / "configs" / "tts_infer.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("custom:\n  device: cuda\n  is_half: true\n"
                   "  t2s_weights_path: GPT_SoVITS/pretrained_models/gsv-v2final-pretrained/s1.ckpt\n"
                   "  version: v2\n"
                   "  vits_weights_path: GPT_SoVITS/pretrained_models/gsv-v2final-pretrained/s2G2333k.pth\n"
                   "v2:\n  version: v2\n", encoding="utf-8")
    reset_gsv_config(tmp_path)
    s = cfg.read_text(encoding="utf-8")
    assert "  version: v2Pro\n" in s and "gsv-v2final" not in s and s.endswith("v2:\n  version: v2\n")
