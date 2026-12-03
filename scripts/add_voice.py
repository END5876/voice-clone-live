"""從 GPT-SoVITS / RVC 整合包的訓練結果新增一個聲音到 voices\\（維護用）。

    .venv\\Scripts\\python scripts\\add_voice.py akubi --ref "D:\\...\\akubi (34).wav" --text "あの削ろうと…"

第一次要加 --gsv 和 --rvc 指定兩個整合包的資料夾，之後記在 data\\add_voice.json。
參數沒給的話會一個一個問（路徑可以直接貼，含引號也沒關係）。

自動做的事：
  - GPT-SoVITS：在 GPT_weights_* / SoVITS_weights_* 找「名字-e數字.ckpt」「名字_e數字_s數字.pth」，各挑 epoch 最大的
    （v2Pro → v2ProPlus → v2 → 舊版，兩種權重要在同一版）
  - RVC：assets\\weights\\名字.pth ＋ logs\\名字\\added_*.index（trained_*.index 不能用）
  - 參考音用 ffmpeg 轉成 32 kHz 單聲道 16-bit wav，長度要 3–10 秒（GPT-SoVITS 的限制）
  - 參考音語言：有假名 → ja、有韓文 → ko、大多英文字母 → en，其他 → zh
  - RVC 音高：參考音基頻 > 220 Hz 當女聲 +12，否則 0（假設使用者是男聲）
  - 快捷鍵：F1–F12 → Ctrl+F1… 第一個沒人用的（跳過全域快捷鍵和介面上改過的）；之後可以在介面上改
  - 先寫到 voices\\_名字_tmp 再改名，程式開著也不會讀到寫一半的資料夾
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.voices import load_voice, next_free_hotkey, norm_hotkey  # noqa: E402

PREFS = ROOT / "data" / "add_voice.json"
GSV_VERSIONS = ["v2Pro", "v2ProPlus", "v2", ""]      # v3 / v4 不支援
FEMALE_F0 = 220.0

VOICE_YAML = """\
name: {name}
hotkey: {hotkey}
prompt_lang: {lang}            # ref.txt 的語言


# 即時變聲的預設值（介面上調整後記在 data/overrides.json，優先於這裡）
rvc:
  pitch: {pitch}                # 半音；男變女約 +12，女變男約 -12
  formant: 0
  index_rate: 0.5
"""


class Fail(Exception):
    pass


# ---------- 找檔案 ----------

def _epoch_files(folder: Path, name: str, pattern: str) -> list[tuple[int, Path]]:
    rx = re.compile(pattern.format(re.escape(name)), re.IGNORECASE)
    out = []
    if folder.is_dir():
        for f in folder.iterdir():
            m = rx.fullmatch(f.name)
            if m and f.is_file():
                out.append((int(m.group(1)), f))
    return sorted(out)


def find_gsv(gsv_root: Path, name: str) -> tuple[Path, Path] | None:
    """回傳 (GPT .ckpt, SoVITS .pth)，找不到回傳 None。"""
    for ver in GSV_VERSIONS:
        suffix = f"_{ver}" if ver else ""
        gpts = _epoch_files(gsv_root / f"GPT_weights{suffix}", name, r"{}-e(\d+)\.ckpt")
        sovs = _epoch_files(gsv_root / f"SoVITS_weights{suffix}", name, r"{}_e(\d+)_s\d+\.pth")
        if gpts and sovs:
            return gpts[-1][1], sovs[-1][1]
        if gpts or sovs:
            raise Fail(f"GPT_weights{suffix} / SoVITS_weights{suffix} 只找到其中一種權重，"
                       "GPT（.ckpt）和 SoVITS（.pth）都要有")
    return None


def find_rvc(rvc_root: Path, name: str) -> tuple[Path, Path | None] | None:
    """回傳 (模型 .pth, added_*.index 或 None)，找不到模型回傳 None。"""
    weights = rvc_root / "assets" / "weights"
    pth = None
    if weights.is_dir():
        pth = next((f for f in weights.iterdir() if f.name.lower() == f"{name.lower()}.pth"), None)
        if pth is None:   # 沒有最終版就用存檔點裡 epoch 最大的
            eps = _epoch_files(weights, name, r"{}_e(\d+)_s\d+\.pth")
            pth = eps[-1][1] if eps else None
    if pth is None:
        return None
    logs = rvc_root / "logs"
    log_dir = next((d for d in logs.iterdir() if d.is_dir() and d.name.lower() == name.lower()), None) \
        if logs.is_dir() else None
    idx = sorted(log_dir.glob("added_*.index"))[-1:] if log_dir else []
    return pth, (idx[0] if idx else None)


# ---------- 參考音 ----------

def ffmpeg_exe() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    bundled = ROOT / "engines" / "gpt-sovits" / "runtime" / "ffmpeg.exe"
    if bundled.exists():
        return str(bundled)
    raise Fail("找不到 ffmpeg（PATH 裡沒有，engines\\gpt-sovits\\runtime 也沒有）")


def convert_ref(src: Path, dst: Path):
    r = subprocess.run([ffmpeg_exe(), "-v", "error", "-y", "-i", str(src),
                        "-ac", "1", "-ar", "32000", "-sample_fmt", "s16", str(dst)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise Fail(f"參考音轉檔失敗：{r.stderr.strip()}")


def analyze_ref(wav: Path) -> tuple[float, float | None]:
    """回傳 (秒數, 基頻中位數 Hz)。基頻用自相關粗估，只拿來猜男聲女聲。"""
    import numpy as np
    import soundfile as sf
    x, sr = sf.read(str(wav), dtype="float32")
    if x.ndim > 1:
        x = x.mean(axis=1)
    f0 = []
    lo, hi = int(sr / 400), int(sr / 70)
    for i in range(0, len(x) - 2048, 1024):
        w = x[i:i + 2048]
        if np.sqrt((w ** 2).mean()) < 0.03:
            continue
        w = w - w.mean()
        c = np.correlate(w, w, "full")[2047:]
        j = lo + int(np.argmax(c[lo:hi]))
        if c[j] > 0.5 * c[0]:
            f0.append(sr / j)
    return len(x) / sr, (float(np.median(f0)) if len(f0) >= 5 else None)


def guess_lang(text: str) -> str:
    if re.search(r"[\u3040-\u30ff]", text):
        return "ja"
    if re.search(r"[\uac00-\ud7af]", text):
        return "ko"
    letters = re.findall(r"[A-Za-z]", text)
    cjk = re.findall(r"[\u4e00-\u9fff]", text)
    return "en" if len(letters) > 2 * len(cjk) else "zh"


def global_hotkeys(config: Path = ROOT / "config.yaml", prefs: Path = ROOT / "data" / "prefs.json") -> set[str]:
    """全域快捷鍵（config.yaml，介面上改過的以 prefs.json 為準），聲音不能用。"""
    import yaml
    try:
        y = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    except OSError:
        y = {}
    hk = dict(y.get("hotkeys") or {})
    hk["ptt_key"] = (y.get("segmenter") or {}).get("ptt_key", "caps lock")
    try:
        hk.update(json.loads(prefs.read_text(encoding="utf-8")).get("hotkeys") or {})
    except (OSError, ValueError):
        pass
    return {norm_hotkey(v) for v in hk.values() if v}


def next_hotkey(voices_dir: Path, reserved: set[str] | None = None,
                overrides: Path = ROOT / "data" / "overrides.json") -> str | None:
    """跳過全域快捷鍵、其他聲音 voice.yaml 寫的、介面上改過的（overrides.json）。"""
    used = global_hotkeys() if reserved is None else set(reserved)
    for y in voices_dir.glob("*/voice.yaml"):
        m = re.search(r"^hotkey:\s*(.+?)\s*$", y.read_text(encoding="utf-8"), re.MULTILINE)
        if m:
            used.add(norm_hotkey(m.group(1)))
    try:
        used |= {norm_hotkey(v) for v in (json.loads(overrides.read_text(encoding="utf-8")).get("hotkey") or {}).values()}
    except (OSError, ValueError):
        pass
    return next_free_hotkey(used)


# ---------- 主流程 ----------

def add_voice(name: str, *, gsv_root: Path | None, rvc_root: Path | None, ref: Path | None, text: str,
              voices_dir: Path, lang: str | None = None, pitch: int | None = None,
              hotkey: str | None = None, display: str | None = None, replace: bool = False) -> dict:
    key = name.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", key):
        raise Fail(f"名字「{name}」只能用英文、數字、底線、連字號（資料夾名稱，RVC 讀不了中文路徑）")
    dst = voices_dir / key
    if dst.exists() and not replace:
        raise Fail(f"voices\\{key} 已經存在，要取代的話加 --replace")

    gsv = find_gsv(gsv_root, name) if gsv_root else None
    rvc = find_rvc(rvc_root, name) if rvc_root else None
    if not gsv and not rvc:
        raise Fail(f"GPT-SoVITS 和 RVC 都找不到「{name}」的權重（檔名要用同一個名字開頭）")
    if gsv and not ref:
        raise Fail("有 GPT-SoVITS 權重，要給參考音檔（--ref）")
    if gsv and not text.strip():
        raise Fail("要給參考音的逐字稿（--text），一字不差")
    if ref and not ref.is_file():
        raise Fail(f"找不到參考音檔 {ref}")

    tmp = voices_dir / f"_{key}_tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    info: dict = {"key": key}
    try:
        f0 = None
        if gsv:
            convert_ref(ref, tmp / "ref.wav")
            dur, f0 = analyze_ref(tmp / "ref.wav")
            if not 3.0 <= dur <= 10.0:
                raise Fail(f"參考音 {dur:.1f} 秒，GPT-SoVITS 只接受 3–10 秒，換一段或先剪過")
            (tmp / "ref.txt").write_text(text.strip(), encoding="utf-8")
            for f in gsv:
                shutil.copy2(f, tmp / f.name)
            info.update(gpt=gsv[0].name, sovits=gsv[1].name, ref_s=round(dur, 2))
        if rvc:
            (tmp / "rvc").mkdir()
            for f in rvc:
                if f:
                    shutil.copy2(f, tmp / "rvc" / f.name)
            info.update(rvc=rvc[0].name, index=rvc[1].name if rvc[1] else None)
            if f0 is None and ref and ref.is_file():   # 只有 RVC 也可以給參考音來猜音高
                convert_ref(ref, tmp / "_probe.wav")
                f0 = analyze_ref(tmp / "_probe.wav")[1]
                (tmp / "_probe.wav").unlink()

        if lang is None:
            lang = guess_lang(text) if text.strip() else "zh"
        if pitch is None:
            pitch = 12 if (f0 or 0) > FEMALE_F0 else 0
        if hotkey is None:   # 取代的話沿用原本的快捷鍵
            hotkey = _old_hotkey(dst) or next_hotkey(voices_dir)
        (tmp / "voice.yaml").write_text(
            VOICE_YAML.format(name=display or name, hotkey=hotkey or "", lang=lang, pitch=pitch),
            encoding="utf-8")
        info.update(lang=lang, pitch=pitch, f0=round(f0) if f0 else None, hotkey=hotkey)

        v = load_voice(tmp)   # 跟程式讀的方式一樣，讀不了就不放進去
        info.update(has_gsv=v.has_gsv, has_rvc=v.has_rvc)

        if dst.exists():
            old = voices_dir / f"_{key}_old"
            shutil.rmtree(old, ignore_errors=True)
            dst.rename(old)
            tmp.rename(dst)
            shutil.rmtree(old, ignore_errors=True)
        else:
            tmp.rename(dst)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return info


def _old_hotkey(folder: Path) -> str | None:
    y = folder / "voice.yaml"
    if y.exists():
        m = re.search(r"^hotkey:\s*(\S+)", y.read_text(encoding="utf-8"), re.MULTILINE)
        return m.group(1).lower() if m else None
    return None


def _ask(prompt: str) -> str:
    return input(prompt).strip().strip('"').strip("'").strip()


def main(argv=None):
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="從 GPT-SoVITS / RVC 的訓練結果新增一個聲音")
    p.add_argument("name", nargs="?", help="訓練時用的名字（權重檔名開頭），也是資料夾名稱")
    p.add_argument("--ref", help="參考音檔（3–10 秒，mp3 / ogg / wav 都可以）")
    p.add_argument("--text", help="參考音的逐字稿，一字不差")
    p.add_argument("--gsv", help="GPT-SoVITS 整合包資料夾（給過一次會記住）")
    p.add_argument("--rvc", help="RVC 整合包資料夾（給過一次會記住）")
    p.add_argument("--lang", choices=["zh", "en", "ja", "ko", "yue"], help="參考音的語言（預設依逐字稿判斷）")
    p.add_argument("--pitch", type=int, help="即時變聲預設音高（預設依參考音判斷 0 或 +12）")
    p.add_argument("--hotkey", help="快捷鍵（預設 F1–F12 第一個沒人用的）")
    p.add_argument("--display", help="介面上顯示的名字（預設跟 name 一樣）")
    p.add_argument("--replace", action="store_true", help="已經有同名的聲音時取代")
    a = p.parse_args(argv)

    prefs = json.loads(PREFS.read_text(encoding="utf-8")) if PREFS.exists() else {}
    gsv = a.gsv or prefs.get("gsv")
    rvc = a.rvc or prefs.get("rvc")
    if not gsv and not rvc:
        gsv = _ask("GPT-SoVITS 整合包資料夾（沒有就直接按 Enter）：") or None
        rvc = _ask("RVC 整合包資料夾（沒有就直接按 Enter）：") or None
    for label, d in (("GPT-SoVITS", gsv), ("RVC", rvc)):
        if d and not Path(d).is_dir():
            print(f"✗ {label} 資料夾不存在：{d}")
            return 1
    if (gsv, rvc) != (prefs.get("gsv"), prefs.get("rvc")):
        PREFS.parent.mkdir(exist_ok=True)
        PREFS.write_text(json.dumps({"gsv": gsv, "rvc": rvc}, ensure_ascii=False, indent=2), encoding="utf-8")

    name = a.name or _ask("名字（訓練時用的，例如 akubi）：")
    gsv_root, rvc_root = (Path(gsv) if gsv else None), (Path(rvc) if rvc else None)
    has_gsv = bool(gsv_root and find_gsv(gsv_root, name))
    if has_gsv:
        ref = a.ref or _ask("參考音檔路徑：")
    else:   # 只有 RVC：參考音只拿來猜音高，可以不給
        ref = a.ref if a.ref is not None else \
            (_ask("參考音檔（只拿來判斷要不要升音高，沒有就直接按 Enter）：") or None)
    text = a.text if a.text is not None else (_ask("參考音的逐字稿：") if has_gsv else "")

    try:
        info = add_voice(name, gsv_root=gsv_root, rvc_root=rvc_root, ref=Path(ref) if ref else None,
                         text=text, voices_dir=ROOT / "voices", lang=a.lang, pitch=a.pitch,
                         hotkey=a.hotkey.lower() if a.hotkey else None, display=a.display, replace=a.replace)
    except Fail as e:
        print(f"✗ {e}")
        return 1

    print(f"✓ 已新增 voices\\{info['key']}（程式開著的話幾秒內會自動出現）")
    if info["has_gsv"]:
        print(f"  語音克隆：{info['gpt']}、{info['sovits']}，參考音 {info['ref_s']} 秒，語言 {info['lang']}")
    else:
        print("  語音克隆：沒有（找不到 GPT-SoVITS 權重）")
    if info["has_rvc"]:
        print(f"  即時變聲：{info['rvc']}，索引 {info['index'] or '沒有（效果會差一點）'}")
    else:
        print("  即時變聲：沒有（找不到 RVC 模型）")
    f0 = f"參考音約 {info['f0']} Hz" if info["f0"] else "沒有參考音可以判斷"
    print(f"  音高 {info['pitch']:+d}（{f0}），快捷鍵 {(info['hotkey'] or '沒有').upper()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
