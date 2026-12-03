"""scripts/add_voice.py：從整合包的訓練結果找權重、建立聲音資料夾（假的整合包，不需要 GPU）。"""
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import add_voice as av  # noqa: E402
from app.voices import VoiceBank  # noqa: E402


def touch(p: Path):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    return p


@pytest.fixture
def packs(tmp_path):
    gsv, rvc = tmp_path / "gsv", tmp_path / "rvc"
    for f in ["GPT_weights_v2Pro/Akubi-e5.ckpt", "GPT_weights_v2Pro/Akubi-e15.ckpt",
              "GPT_weights_v2Pro/Akubi-e10.ckpt", "GPT_weights_v2Pro/akubi2-e20.ckpt",
              "SoVITS_weights_v2Pro/Akubi_e4_s268.pth", "SoVITS_weights_v2Pro/Akubi_e8_s536.pth",
              "GPT_weights_v4/Other-e15.ckpt"]:
        touch(gsv / f)
    touch(rvc / "assets/weights/akubi.pth")
    touch(rvc / "assets/weights/akubi_e100_s900.pth")
    touch(rvc / "logs/akubi/added_IVF1_Flat_nprobe_1_akubi_v2.index")
    touch(rvc / "logs/akubi/trained_IVF1_Flat_nprobe_1_akubi_v2.index")
    return gsv, rvc


def tone(path: Path, hz: float, secs: float, sr=32000):
    t = np.arange(int(sr * secs)) / sr
    sf.write(str(path), (0.3 * np.sin(2 * np.pi * hz * t)).astype(np.float32), sr)
    return path


def test_find_latest_epoch_case_insensitive(packs):
    gsv, rvc = packs
    gpt, sov = av.find_gsv(gsv, "akubi")
    assert (gpt.name, sov.name) == ("Akubi-e15.ckpt", "Akubi_e8_s536.pth")   # 不會撿到 akubi2
    pth, idx = av.find_rvc(rvc, "AKUBI")
    assert pth.name == "akubi.pth" and idx.name.startswith("added_")
    assert av.find_gsv(gsv, "other") is None      # v4 不支援
    assert av.find_rvc(rvc, "nobody") is None


def test_only_one_kind_of_gsv_weight_fails(tmp_path):
    touch(tmp_path / "GPT_weights_v2Pro/solo-e15.ckpt")
    with pytest.raises(av.Fail, match="都要有"):
        av.find_gsv(tmp_path, "solo")


def test_guess_lang():
    assert av.guess_lang("あの削ろうとし 今月は") == "ja"
    assert av.guess_lang("안녕하세요") == "ko"
    assert av.guess_lang("hello there my friend") == "en"
    assert av.guess_lang("你說你覺得自己是渣皮欸") == "zh"


def test_add_voice_end_to_end(packs, tmp_path):
    gsv, rvc = packs
    voices = tmp_path / "voices"
    touch(voices / "taffy/rvc/taffy.pth")
    (voices / "taffy/voice.yaml").write_text("name: Taffy\nhotkey: f1\n", encoding="utf-8")
    ref = tone(tmp_path / "ref.wav", 300, 5)
    info = av.add_voice("Akubi", gsv_root=gsv, rvc_root=rvc, ref=ref, text="あの削ろうとし",
                        voices_dir=voices)
    assert info["has_gsv"] and info["has_rvc"]
    assert (info["lang"], info["pitch"], info["hotkey"]) == ("ja", 12, "f2")
    assert not list(voices.glob("_*"))             # 暫存資料夾清掉了
    bank = VoiceBank(voices)
    bank.rescan(force=True)
    v = bank.voices["akubi"]
    assert not bank.problems
    assert v.gpt_path.name == "Akubi-e15.ckpt" and v.rvc_index.name.startswith("added_")
    assert sf.info(str(v.ref_wav)).samplerate == 32000

    with pytest.raises(av.Fail, match="已經存在"):
        av.add_voice("akubi", gsv_root=gsv, rvc_root=rvc, ref=ref, text="x", voices_dir=voices)
    info = av.add_voice("akubi", gsv_root=gsv, rvc_root=rvc, ref=tone(tmp_path / "low.wav", 120, 5),
                        text="測試", voices_dir=voices, replace=True)
    assert (info["lang"], info["pitch"], info["hotkey"]) == ("zh", 0, "f2")   # 取代沿用快捷鍵


def test_bad_ref_length_leaves_nothing(packs, tmp_path):
    gsv, rvc = packs
    voices = tmp_path / "voices"
    with pytest.raises(av.Fail, match="3–10 秒"):
        av.add_voice("akubi", gsv_root=gsv, rvc_root=rvc, ref=tone(tmp_path / "s.wav", 300, 1.5),
                     text="短", voices_dir=voices)
    assert not voices.exists() or not any(voices.iterdir())


def test_rejects_non_ascii_name(packs, tmp_path):
    with pytest.raises(av.Fail, match="只能用英文"):
        av.add_voice("阿庫比", gsv_root=None, rvc_root=packs[1], ref=None, text="", voices_dir=tmp_path)


def test_only_rvc(packs, tmp_path):
    """只有 RVC：不用參考音和逐字稿；有給參考音就拿來猜音高，但不會變成語音克隆。"""
    gsv, rvc = packs
    touch(rvc / "assets/weights/solo.pth")
    voices = tmp_path / "voices"
    info = av.add_voice("solo", gsv_root=gsv, rvc_root=rvc, ref=None, text="", voices_dir=voices)
    assert (info["has_gsv"], info["has_rvc"], info["pitch"], info["index"]) == (False, True, 0, None)
    info = av.add_voice("solo", gsv_root=gsv, rvc_root=rvc, ref=tone(tmp_path / "hi.wav", 300, 5), text="",
                        voices_dir=voices, replace=True)
    assert (info["has_gsv"], info["pitch"]) == (False, 12)
    assert not (voices / "solo" / "ref.wav").exists()


def test_only_gsv(packs, tmp_path):
    gsv, _ = packs
    info = av.add_voice("akubi", gsv_root=gsv, rvc_root=None, ref=tone(tmp_path / "r.wav", 300, 5),
                        text="你好你好", voices_dir=tmp_path / "voices")
    assert (info["has_gsv"], info["has_rvc"]) == (True, False)


def test_next_hotkey_skips_global_hotkeys(tmp_path):
    voices = tmp_path / "voices"
    for i, k in enumerate(["f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f11"]):
        (voices / f"v{i}").mkdir(parents=True)
        (voices / f"v{i}/voice.yaml").write_text(f"name: v{i}\nhotkey: {k}\n", encoding="utf-8")
    g = av.global_hotkeys(prefs=tmp_path / "none.json")     # 真的 config.yaml
    assert {"f9", "f10", "f12", "caps lock"} <= g
    ov = tmp_path / "ov.json"
    assert av.next_hotkey(voices, g, overrides=ov) == "ctrl+f1"     # F9、F10、F12 是全域的，F 鍵用完換 Ctrl
    ov.write_text('{"hotkey": {"v0": "ctrl+f1"}}', encoding="utf-8")
    assert av.next_hotkey(voices, g, overrides=ov) == "ctrl+f2"     # 介面上改過的也要跳過
    assert av.next_hotkey(voices, set(), overrides=tmp_path / "none.json") == "f9"


def test_global_hotkeys_follow_prefs(tmp_path):
    prefs = tmp_path / "prefs.json"
    prefs.write_text('{"hotkeys": {"next_voice": "Ctrl+N"}}', encoding="utf-8")
    g = av.global_hotkeys(prefs=prefs)
    assert "ctrl+n" in g and "f9" not in g
