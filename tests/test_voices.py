"""聲音庫熱插拔、.zip 聲音包匯入匯出、刪除復原的測試（不需要 GPU / torch）。"""
import json
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import fake_tts_server  # noqa: E402
from app.voices import VoiceBank, export_zip, import_zip  # noqa: E402


def make_voice(folder: Path, name=None, gsv=True, rvc=False, hotkey=None):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "voice.yaml").write_text(f"name: {name or folder.name.title()}\n" +
                                       (f"hotkey: {hotkey}\n" if hotkey else ""), encoding="utf-8")
    if gsv:
        (folder / "ref.wav").write_bytes(fake_tts_server.wav_header(data_size=0))
        (folder / "ref.txt").write_text("測試", encoding="utf-8")
    if rvc:
        (folder / "rvc").mkdir(exist_ok=True)
        (folder / "rvc" / "model.pth").write_bytes(b"x")
    return folder


def zip_dir(folder: Path, out: Path, nested=True) -> Path:
    with zipfile.ZipFile(out, "w") as zf:
        for f in folder.rglob("*"):
            if f.is_file():
                rel = f.relative_to(folder).as_posix()
                zf.write(f, f"{folder.name}/{rel}" if nested else rel)
    return out


@pytest.fixture()
def bank(tmp_path):
    root = tmp_path / "voices"
    make_voice(root / "alice", hotkey="f1")
    return VoiceBank(root, "alice", overrides_path=tmp_path / "ov.json", trash_dir=tmp_path / "trash")


def test_empty_folder_is_allowed(tmp_path):
    b = VoiceBank(tmp_path / "voices")
    assert b.voices == {} and b.current is None and b.next("clone") is None


def test_new_folder_waits_until_copy_finishes(bank):
    make_voice(bank.root / "bob")
    assert bank.rescan() == {}                         # 第一次看到：可能還在複製，先等
    assert bank.rescan() == {"added": ["bob"], "updated": [], "removed": [], "failed": []}
    assert bank.voices["bob"].name == "Bob"
    assert bank.rescan() == {}


def test_still_changing_folder_is_not_applied(bank):
    d = make_voice(bank.root / "bob")
    bank.rescan()
    (d / "big.pth").write_bytes(b"x" * 10)            # 複製中，內容還在變
    assert bank.rescan() == {}
    assert "bob" not in bank.voices
    assert bank.rescan()["added"] == ["bob"]


def test_update_and_remove(bank):
    (bank.root / "alice" / "voice.yaml").write_text("name: 愛麗絲\nhotkey: F2\n", encoding="utf-8")
    bank.rescan()
    assert bank.rescan()["updated"] == ["alice"]
    assert bank.voices["alice"].name == "愛麗絲" and bank.voices["alice"].hotkey == "f2"

    import shutil
    shutil.rmtree(bank.root / "alice")
    assert bank.rescan()["removed"] == ["alice"]       # 移除不用等第二次
    assert bank.current is None


def test_broken_folder_reports_problem_and_others_keep_working(bank):
    d = make_voice(bank.root / "bad")
    (d / "ref.txt").unlink()
    bank.rescan()
    ch = bank.rescan()
    assert ch["failed"] == ["bad"] and "ref.txt" in bank.problems["bad"]
    assert "alice" in bank.voices and "bad" not in bank.voices

    (d / "voice.yaml").write_text("name: [壞掉\n", encoding="utf-8")
    (d / "ref.txt").write_text("好了", encoding="utf-8")
    bank.rescan(), bank.rescan()
    assert "voice.yaml" in bank.problems["bad"]

    (d / "voice.yaml").write_text("name: 修好了\n", encoding="utf-8")
    bank.rescan()
    assert bank.rescan()["added"] == ["bad"] and "bad" not in bank.problems


def test_ignores_underscore_and_dot_folders(bank):
    make_voice(bank.root / "_incoming-123")
    make_voice(bank.root / ".hidden")
    bank.rescan(), bank.rescan()
    assert set(bank.voices) == {"alice"}


def test_import_nested_and_flat_zip(tmp_path, bank):
    src = make_voice(tmp_path / "src" / "carol", name="卡蘿", rvc=True)
    assert import_zip(zip_dir(src, tmp_path / "x.zip"), bank.root) == "carol"
    flat = make_voice(tmp_path / "src2" / "whatever")
    assert import_zip(zip_dir(flat, tmp_path / "dave.zip", nested=False), bank.root) == "dave"
    bank.rescan(force=True)
    assert bank.voices["carol"].name == "卡蘿" and bank.voices["carol"].has_rvc
    assert "dave" in bank.voices
    assert not [p for p in bank.root.iterdir() if p.name.startswith("_")]   # 暫存資料夾清乾淨


def test_import_rejects_bad_zips(tmp_path, bank):
    (tmp_path / "junk.zip").write_bytes(b"not a zip")
    with pytest.raises(ValueError, match="不是有效"):
        import_zip(tmp_path / "junk.zip", bank.root)

    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../../escape.txt", "x")
    with pytest.raises(ValueError, match="不安全"):
        import_zip(evil, bank.root)
    assert not (tmp_path / "escape.txt").exists()

    incomplete = tmp_path / "half.zip"
    with zipfile.ZipFile(incomplete, "w") as zf:
        zf.writestr("half/voice.yaml", "name: 半套\n")
        zf.writestr("half/ref.wav", "x")                 # 少了 ref.txt
    with pytest.raises(ValueError, match="不完整"):
        import_zip(incomplete, bank.root)
    assert not (bank.root / "half").exists()


def test_import_existing_name_needs_replace(tmp_path, bank):
    src = make_voice(tmp_path / "src" / "alice", name="新的愛麗絲")
    z = zip_dir(src, tmp_path / "alice.zip")
    with pytest.raises(FileExistsError):
        bank.import_zip(z)
    assert bank.voices["alice"].name == "Alice"
    assert bank.import_zip(z, replace=True) == "alice"
    assert bank.voices["alice"].name == "新的愛麗絲"
    assert len(list(bank.trash_dir.iterdir())) == 1   # 舊的移到回收區，不是直接刪掉


def test_zip_dropped_into_voices_folder(tmp_path, bank):
    src = make_voice(tmp_path / "src" / "erin")
    zip_dir(src, bank.root / "erin.zip")
    assert bank.rescan() == {}                          # 可能還在下載
    assert bank.rescan()["added"] == ["erin"]
    assert not (bank.root / "erin.zip").exists()

    (bank.root / "broken.zip").write_bytes(b"nope")
    bank.rescan()
    assert bank.rescan()["failed"] == ["broken.zip"]
    assert bank.rescan() == {}                          # 檔案沒變就不重試、不重複報錯
    (bank.root / "broken.zip").unlink()
    bank.rescan()
    assert "broken.zip" not in bank.problems


def test_trash_and_restore_keep_overrides(bank):
    make_voice(bank.root / "bob", rvc=True)
    bank.rescan(force=True)
    bank.select("bob")
    bank.voices["bob"].rvc["pitch"] = 12
    bank.save_overrides()

    tid = bank.trash("bob")
    assert "bob" not in bank.voices and bank.current_key == "alice"
    assert json.loads(bank.overrides_path.read_text(encoding="utf-8"))["rvc"]["bob"]["pitch"] == 12
    bank.save_overrides()                               # 不在的聲音的設定也要留著
    assert json.loads(bank.overrides_path.read_text(encoding="utf-8"))["rvc"]["bob"]["pitch"] == 12

    assert bank.restore(tid) == "bob"
    assert bank.voices["bob"].rvc["pitch"] == 12
    with pytest.raises(KeyError):
        bank.restore("../alice~1")


def test_export_then_import_roundtrip(tmp_path, bank):
    out = bank.export("alice", tmp_path / "exports")
    assert out.name == "alice.zip"
    with zipfile.ZipFile(out) as zf:
        assert "alice/voice.yaml" in zf.namelist()
    other = tmp_path / "other"
    assert import_zip(out, other) == "alice"
    assert (other / "alice" / "ref.wav").exists()
    assert export_zip(bank.root / "alice", tmp_path / "e2.zip").exists()


def test_auto_finds_vb_cable_with_any_naming():
    from app.audio_io import find_device
    apis = [{"name": "MME"}, {"name": "Windows WASAPI"}]

    def dev(name, out, api=0):
        return {"name": name, "max_input_channels": 0 if out else 2, "max_output_channels": 2 if out else 0, "hostapi": api}

    plain = [dev("喇叭 (Realtek)", True), dev("CABLE Input (VB-Audio Virtual Cable)", True),
             dev("CABLE Input (VB-Audio Virtual Cable)", True, api=1)]
    assert find_device("auto", "output", plain, apis) == 2            # 同一個裝置優先 WASAPI
    garbled = [dev("剞攜闔親瑞 (VB-Audio Cable A)", False), dev("剞攜栨汒 (VB-Audio Cable A)", True),
               dev("VoiceMeeter Input (VB-Audio VoiceMeeter VAIO)", True)]
    assert find_device("auto", "output", garbled, apis) == 1          # 名稱亂碼也認得，不會選到 VoiceMeeter
    with pytest.raises(ValueError, match="vb-audio.com"):
        find_device("auto", "output", [dev("喇叭 (Realtek)", True)], apis)


def test_trash_keeps_recent_and_purges_old(tmp_path, bank):
    import os
    import time as _t
    old_mtime = _t.time() - 30 * 86400
    os.utime(bank.root / "alice", (old_mtime, old_mtime))   # 很久沒改過的聲音
    tid = bank.trash("alice")
    bank.purge_trash()
    assert (bank.trash_dir / tid).exists()                     # 剛刪的不能被當成舊的清掉
    stale = bank.trash_dir / "bob~old"
    stale.mkdir()
    os.utime(stale, (old_mtime, old_mtime))
    bank.purge_trash()
    assert not stale.exists() and (bank.trash_dir / tid).exists()


def test_reset_gsv_config_only_touches_custom(tmp_path):
    from app.engines import GSV_BASE, reset_gsv_config
    for rel in GSV_BASE.values():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"x")
    cfg = tmp_path / "GPT_SoVITS" / "configs" / "tts_infer.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("custom:\n  device: cuda\n"
                   r"  t2s_weights_path: D:\me\voices\alice\a.ckpt" "\n"
                   r"  vits_weights_path: D:\me\voices\alice\b.pth" "\n"
                   "v2:\n  t2s_weights_path: keep.ckpt\n", encoding="utf-8")
    reset_gsv_config(tmp_path)
    s = cfg.read_text(encoding="utf-8")
    assert r"D:\me" not in s and "s1v3.ckpt" in s and "s2Gv2Pro.pth" in s
    assert "  device: cuda" in s and "  t2s_weights_path: keep.ckpt" in s


def test_list_devices_dedupes_and_flags_cable():
    from app.audio_io import find_device, list_devices
    apis = [{"name": "MME"}, {"name": "Windows WASAPI"}, {"name": "Windows DirectSound"}]

    def dev(name, out, api):
        return {"name": name, "max_input_channels": 0 if out else 1, "max_output_channels": 2 if out else 0,
                "hostapi": api}

    devices = [dev("耳麥式麥克風 (ACME H9 / ACME H7 -", False, 0),          # MME 名稱被截斷
               dev("耳麥式麥克風 (ACME H9 / ACME H7 - Chat)", False, 1),
               dev("耳麥式麥克風 (ACME H9 / ACME H7 - Chat)", False, 2),     # DirectSound 不列
               dev("剞攜闔親瑞 (VB-Audio Cable A)", False, 1),
               dev("喇叭 (ACME H9 / ACME H7 - Gam", True, 0),
               dev("喇叭 (ACME H9 / ACME H7 - Game)", True, 1),
               dev("剞攜栨汒 (VB-Audio Cable A)", True, 1)]
    d = list_devices(devices, apis)
    assert [x["name"] for x in d["inputs"]] == ["耳麥式麥克風 (ACME H9 / ACME H7 - Chat)", "剞攜闔親瑞 (VB-Audio Cable A)"]
    assert [x["cable"] for x in d["inputs"]] == [False, True]
    assert [x["name"] for x in d["outputs"]] == ["喇叭 (ACME H9 / ACME H7 - Game)", "剞攜栨汒 (VB-Audio Cable A)"]
    # 存起來的完整名稱要找回 WASAPI 那一個
    assert find_device("喇叭 (ACME H9 / ACME H7 - Game)", "output", devices, apis) == 5
    assert find_device("default", "output", devices, apis) is None and find_device("", "input", devices, apis) is None
    with pytest.raises(ValueError, match="拔掉"):
        find_device("不存在的耳機", "output", devices, apis)


# ---------------- 快捷鍵自動配與介面修改 ----------------
def test_auto_hotkeys_fill_and_resolve_conflicts(tmp_path):
    from app.voices import norm_hotkey
    root = tmp_path / "voices"
    make_voice(root / "a", hotkey="f1")
    make_voice(root / "b", hotkey="f9")          # 撞到全域
    make_voice(root / "c")                       # 沒有快捷鍵
    make_voice(root / "d", hotkey="F1")          # 撞到 a
    bank = VoiceBank(root, overrides_path=tmp_path / "ov.json")
    changed = bank.auto_hotkeys(["f9", "f10", "caps lock"])
    assert sorted(changed) == ["b", "c", "d"]
    assert [bank.voices[k].hotkey for k in "abcd"] == ["f1", "f2", "f3", "f4"]
    assert bank.auto_hotkeys(["f9"]) == []       # 第二次沒事做
    # 存在 overrides.json，重新讀還在；voice.yaml 沒被改
    bank2 = VoiceBank(root, overrides_path=tmp_path / "ov.json")
    assert bank2.voices["c"].hotkey == "f3"
    assert "hotkey" not in (root / "c" / "voice.yaml").read_text(encoding="utf-8")
    assert norm_hotkey(" Ctrl + Shift+F1 ") == "ctrl+shift+f1"


def test_auto_hotkeys_new_voice_yields(tmp_path):
    root = tmp_path / "voices"
    make_voice(root / "zed", hotkey="f1")
    bank = VoiceBank(root, overrides_path=tmp_path / "ov.json")
    make_voice(root / "amy", hotkey="f1")        # 新匯入的包剛好也寫 F1，名字排在前面
    bank.rescan(force=True)
    assert bank.auto_hotkeys([], new=["amy"]) == ["amy"]
    assert (bank.voices["zed"].hotkey, bank.voices["amy"].hotkey) == ("f1", "f2")


def test_auto_hotkeys_after_f_keys_run_out(tmp_path):
    root = tmp_path / "voices"
    for i in range(1, 13):
        make_voice(root / f"v{i:02}", hotkey=f"f{i}")
    make_voice(root / "w1")
    make_voice(root / "w2")
    bank = VoiceBank(root, overrides_path=tmp_path / "ov.json")
    bank.auto_hotkeys([])
    assert (bank.voices["w1"].hotkey, bank.voices["w2"].hotkey) == ("ctrl+f1", "ctrl+f2")


def test_cleared_hotkey_is_not_refilled(tmp_path):
    root = tmp_path / "voices"
    make_voice(root / "a", hotkey="f1")
    bank = VoiceBank(root, overrides_path=tmp_path / "ov.json")
    bank.set_hotkey("a", "")
    assert bank.voices["a"].hotkey is None
    assert bank.auto_hotkeys([]) == []
    assert VoiceBank(root, overrides_path=tmp_path / "ov.json").voices["a"].hotkey is None


def test_rename_moves_folder_yaml_and_overrides(tmp_path):
    root = tmp_path / "voices"
    make_voice(root / "alice", hotkey="f1")
    make_voice(root / "bob", rvc=True)
    (root / "bob" / "voice.yaml").write_text("# 我的註解\nname: Bob\nrvc:\n  pitch: 3\n", encoding="utf-8")
    ov = tmp_path / "ov.json"
    b = VoiceBank(root, "bob", overrides_path=ov, trash_dir=tmp_path / "trash")
    b.voices["bob"].rvc["pitch"] = 7
    b.save_overrides()
    b.set_hotkey("bob", "f5")

    assert b.rename("bob", "  小  明 ") == "小 明"
    assert not (root / "bob").exists() and (root / "小 明" / "rvc" / "model.pth").exists()
    text = (root / "小 明" / "voice.yaml").read_text(encoding="utf-8")
    assert text.startswith("# 我的註解\nname: \"小 明\"\n") and "pitch: 3" in text      # 註解與其他設定留著
    assert list(b.voices) == ["alice", "小 明"] and b.current_key == "小 明"           # 位置、目前選的不變
    v = b.voices["小 明"]
    assert v.name == "小 明" and v.rvc["pitch"] == 7 and v.hotkey == "f5"
    data = json.loads(ov.read_text(encoding="utf-8"))
    assert "bob" not in data["rvc"] and "bob" not in data["hotkey"]
    assert b.rescan() == {} and b.rescan() == {}                                      # 熱插拔不會當成刪掉又新增

    # 沒有 name 那一行：加在最前面；只改大小寫
    (root / "alice" / "voice.yaml").write_text("hotkey: f1\n", encoding="utf-8")
    b.rescan(force=True)
    assert b.rename("alice", "Alice") == "Alice"
    assert (root / "Alice").is_dir() and b.voices["Alice"].name == "Alice"
    assert (root / "Alice" / "voice.yaml").read_text(encoding="utf-8") == 'name: "Alice"\nhotkey: f1\n'


def test_rename_rejects_bad_names(tmp_path, bank):
    make_voice(bank.root / "bob")
    bank.rescan(force=True)
    with pytest.raises(FileExistsError):
        bank.rename("alice", "bob")
    for bad in ("", "  ", "a/b", "a:b", "_x", "x.", "長" * 41):
        with pytest.raises(ValueError):
            bank.rename("alice", bad)
    with pytest.raises(KeyError):
        bank.rename("nobody", "x")
    (bank.root / "bob" / "voice.yaml").write_text("name: Bob\nrvc: [壞掉\n", encoding="utf-8")
    bank.voices["bob"].name = "Bob"                     # 假裝之前讀得到
    with pytest.raises(ValueError):
        bank.rename("bob", "卡蘿")
    assert (bank.root / "bob").is_dir() and (bank.root / "alice").is_dir()             # 失敗時資料夾不動
