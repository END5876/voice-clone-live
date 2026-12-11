"""列出某個 Python 環境的關鍵套件版本，以及 torch 支援哪些顯示卡架構（開發用）。

    engines\\rvc\\runtime\\python.exe -I -X utf8 scripts\\dev\\runtime_versions.py
    engines\\gpt-sovits\\runtime\\python.exe -I -X utf8 scripts\\dev\\runtime_versions.py
    runtime\\python.exe -X utf8 scripts\\dev\\runtime_versions.py

顯示卡架構對照：GTX 16 = sm_75、RTX 30 = sm_86、RTX 40 = sm_89（用 sm_86 的也能跑）、RTX 50 = sm_120。
2026-12-04 兩個引擎都是 Python 3.9.13 + torch 2.0.0+cu118，架構只到 sm_90，RTX 50 跑不起來。
"""
import importlib.metadata as m
import sys

NAMES = ["torch", "torchaudio", "torchvision", "numpy", "fairseq", "faiss-cpu", "onnxruntime", "onnxruntime-gpu",
         "onnxruntime-directml", "xformers", "transformers", "librosa", "av", "scipy", "numba", "torchcrepe",
         "pyworld", "praat-parselmouth", "peft", "funasr", "modelscope", "pytorch-lightning", "fastapi", "gradio",
         "torch-directml", "omegaconf", "hydra-core", "ctranslate2", "faster-whisper", "nvidia-cublas-cu12",
         "nvidia-cuda-nvrtc-cu12", "silero-vad"]

print("python", sys.version.split()[0])
for n in NAMES:
    try:
        print(f"  {n:24s} {m.version(n)}")
    except m.PackageNotFoundError:
        pass
try:
    import torch
    print("  torch.version.cuda", torch.version.cuda, " cudnn", torch.backends.cudnn.version())
    print("  支援的架構", torch.cuda.get_arch_list())
    if torch.cuda.is_available():
        print("  這張卡", torch.cuda.get_device_name(0), "sm_%d%d" % torch.cuda.get_device_capability(0))
except Exception as e:  # noqa: BLE001
    print("  torch 不能用：", e)
