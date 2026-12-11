"""聲音庫：掃描 voices/<名字>/ 資料夾，支援熱插拔、匯入與匯出 .zip 聲音包。

一個聲音可以有兩種素材，有哪種就能用哪個模式：
  語音克隆（GPT-SoVITS）：ref.wav + ref.txt，選用 *.ckpt + *.pth（放在資料夾根目錄）
  即時變聲（RVC）：      rvc/*.pth + 選用 rvc/*.index
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import yaml

RVC_DEFAULTS = {"pitch": 0, "formant": 0.0, "index_rate": 0.5}
IGNORED_PREFIXES = ("_", ".")
# 新聲音自動配的快捷鍵，依序找第一個沒人用的
HOTKEY_CANDIDATES = ([f"f{i}" for i in range(1, 13)] + [f"ctrl+f{i}" for i in range(1, 13)]
                     + [f"ctrl+shift+f{i}" for i in range(1, 13)] + [f"alt+f{i}" for i in range(1, 13)])


def norm_hotkey(k) -> str:
    """統一寫法：小寫、+ 前後不留空白（"Ctrl + F1" → "ctrl+f1"）。"""
    s = str(k or "").strip().lower()
    return "+".join(p.strip() for p in s.split("+")) if s else ""


def next_free_hotkey(used) -> str | None:
    used = {norm_hotkey(u) for u in used}
    return next((k for k in HOTKEY_CANDIDATES if k not in used), None)

MAX_ZIP_BYTES = 8 * 1024**3          # 解壓後上限，避免惡意壓縮檔塞爆硬碟
BAD_KEY_CHARS = '<>:"/\\|?*'
NAME_MAX = 40


@dataclass
class Voice:
    key: str
    name: str
    ref_wav: Path | None = None
    ref_text: str = ""
    prompt_lang: str = "zh"
    hotkey: str | None = None
    gpt_path: Path | None = None
    sovits_path: Path | None = None
    aux_refs: list[Path] = field(default_factory=list)
    rvc_pth: Path | None = None
    rvc_index: Path | None = None
    rvc: dict = field(default_factory=lambda: dict(RVC_DEFAULTS))

    @property
    def has_gsv(self) -> bool:
        return self.ref_wav is not None

    @property
    def has_rvc(self) -> bool:
        return self.rvc_pth is not None

    def supports(self, mode: str) -> bool:
        return self.has_gsv if mode == "clone" else self.has_rvc

    def summary(self) -> dict:
        return {
            "key": self.key, "name": self.name, "hotkey": self.hotkey,
            "gsv": self.has_gsv, "gsv_finetuned": bool(self.gpt_path or self.sovits_path),
            "rvc": self.has_rvc, "rvc_index": self.rvc_index is not None,
            "pitch": int(self.rvc.get("pitch", 0) or 0),      # 介面上調的音高（音效板換聲音時當預設）
        }


def _first(folder: Path, *patterns: str) -> Path | None:
    if not folder.is_dir():
        return None
    for pat in patterns:
        hits = sorted(folder.glob(pat))
        if hits:
            return hits[0]
    return None


def _pick_index(folder: Path) -> Path | None:
    """RVC 要用 added_*.index，trained_*.index 不能用。"""
    if not folder.is_dir():
        return None
    hits = sorted(folder.glob("*.index"))
    added = [h for h in hits if h.name.startswith("added")]
    usable = added or [h for h in hits if not h.name.startswith("trained")]
    return usable[0] if usable else None


def load_voice(folder: Path) -> Voice:
    """讀一個聲音的資料夾。素材不齊丟 FileNotFoundError，voice.yaml 寫錯丟 ValueError；訊息不含資料夾名稱。"""
    meta = {}
    if (folder / "voice.yaml").exists():
        try:
            meta = yaml.safe_load((folder / "voice.yaml").read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            mark = getattr(e, "problem_mark", None)
            where = f"第 {mark.line + 1} 行" if mark else ""
            raise ValueError(f"voice.yaml {where}格式寫錯了，檢查冒號和縮排") from e
        if not isinstance(meta, dict):
            raise ValueError("voice.yaml 格式寫錯了，應該是「名稱: 值」一行一項")

    ref_wav = folder / meta.get("ref_wav", "ref.wav")
    ref_txt = folder / meta.get("ref_text_file", "ref.txt")
    has_gsv = ref_wav.exists()
    if has_gsv and not ref_txt.exists():
        raise FileNotFoundError(f"有 {ref_wav.name} 但缺少 {ref_txt.name}（參考音檔的逐字稿）")

    rvc_dir = folder / "rvc"
    rvc_cfg = dict(RVC_DEFAULTS)
    rvc_cfg.update({k: v for k, v in (meta.get("rvc") or {}).items() if k in RVC_DEFAULTS})

    v = Voice(
        key=folder.name,
        name=str(meta.get("name") or folder.name),
        ref_wav=ref_wav if has_gsv else None,
        ref_text=ref_txt.read_text(encoding="utf-8").strip() if has_gsv else "",
        prompt_lang=meta.get("prompt_lang", "zh"),
        hotkey=norm_hotkey(meta.get("hotkey")) or None,
        gpt_path=_first(folder, "*.ckpt") if has_gsv else None,
        sovits_path=_first(folder, "*.pth") if has_gsv else None,
        aux_refs=[folder / p for p in meta.get("aux_refs", []) or []],
        rvc_pth=_first(rvc_dir, "*.pth"),
        rvc_index=_pick_index(rvc_dir),
        rvc=rvc_cfg,
    )
    if not v.has_gsv and not v.has_rvc:
        raise FileNotFoundError("沒有 ref.wav（語音克隆）也沒有 rvc\\*.pth（即時變聲）")
    return v


def _signature(folder: Path) -> tuple:
    """資料夾內容的指紋（檔名、大小、修改時間），用來偵測新增或改動。"""
    out = []
    for f in sorted(folder.rglob("*")):
        try:
            if f.is_file():
                st = f.stat()
                out.append((str(f.relative_to(folder)), st.st_size, st.st_mtime_ns))
        except OSError:
            pass
    return tuple(out)


def _signature_file(path: Path) -> tuple:
    try:
        st = path.stat()
        return ((path.name, st.st_size, st.st_mtime_ns),)
    except OSError:
        return ()


def _clean_key(name: str) -> str:
    key = "".join("_" if c in BAD_KEY_CHARS else c for c in name).strip(" .")
    if not key or key.startswith(IGNORED_PREFIXES):
        raise ValueError(f"名稱「{name}」不能用，請改成一般的英文或中文名字")
    return key


def _yaml_with_name(folder: Path, name: str) -> str:
    """voice.yaml 改了 name 之後的內容：只換最上層的 name 那一行（保留其他設定與註解），沒有就加在最前面。"""
    path = folder / "voice.yaml"
    line = f"name: {json.dumps(name, ensure_ascii=False)}"     # JSON 字串也是合法的 YAML 字串
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    pat = re.compile(r"^name[ \t]*:.*$", re.MULTILINE)
    text = pat.sub(lambda _: line, text, count=1) if pat.search(text) else f"{line}\n{text}"
    try:
        meta = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        meta = None
    if not isinstance(meta, dict) or meta.get("name") != name:
        raise ValueError("voice.yaml 格式看不懂，沒辦法改名字；檢查一下 name 那一行")
    return text


def _write_yaml(folder: Path, text: str):
    tmp = folder / "voice.yaml.tmp"
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(folder / "voice.yaml")


def _move_to_trash(src: Path, dst: Path):
    shutil.move(str(src), str(dst))
    os.utime(dst)          # 搬移會保留舊的修改時間；改成現在，回收區才會從刪除當下開始算 7 天


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"


class VoiceBank:
    """聲音庫，支援熱插拔：rescan() 會比對資料夾指紋，套用新增、改動、移除。

    資料夾內容要連續兩次掃描都一樣才套用，避免讀到複製到一半的檔案。
    名稱以 _ 或 . 開頭的資料夾會略過（例如解壓中的暫存資料夾）。
    丟進 voices/ 的 .zip 會自動解壓成資料夾，成功後刪掉 zip。
    """

    def __init__(self, root: str | Path, default: str | None = None, overrides_path: str | Path | None = None,
                 trash_dir: str | Path | None = None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        # 介面上調過的 RVC 音高等設定存在這裡，不改動 voice.yaml（保留你的註解）
        self.overrides_path = Path(overrides_path) if overrides_path else None
        self.trash_dir = Path(trash_dir) if trash_dir else self.root.resolve().parent / "data" / "trash"
        self.voices: dict[str, Voice] = {}
        self.problems: dict[str, str] = {}      # 資料夾或 zip 名稱 → 為什麼不能用
        self._applied: dict[str, tuple] = {}    # 已套用的指紋
        self._pending: dict[str, tuple] = {}    # 看到改動、等下一次確認
        self.current_key: str | None = None
        self.purge_trash()
        self.rescan(force=True)
        if default in self.voices:
            self.current_key = default

    def purge_trash(self, days: float = 7):
        """回收區只留最近幾天（一個聲音的模型就幾百 MB）。"""
        if not self.trash_dir.is_dir():
            return
        cutoff = time.time() - days * 86400
        for p in self.trash_dir.iterdir():
            try:
                if p.stat().st_mtime < cutoff:
                    shutil.rmtree(p) if p.is_dir() else p.unlink()
            except OSError:
                pass

    # ---------- 查詢 ----------
    @property
    def current(self) -> Voice | None:
        return self.voices.get(self.current_key) if self.current_key else None

    def select(self, key: str) -> Voice:
        if key not in self.voices:
            raise KeyError(key)
        self.current_key = key
        return self.voices[key]

    def next(self, mode: str | None = None) -> Voice | None:
        keys = [k for k in self.voices if mode is None or self.voices[k].supports(mode)] or list(self.voices)
        if not keys:
            return None
        if self.current_key not in keys:
            return self.select(keys[0])
        return self.select(keys[(keys.index(self.current_key) + 1) % len(keys)])

    def first_supporting(self, mode: str) -> Voice | None:
        return next((v for v in self.voices.values() if v.supports(mode)), None)

    # ---------- 熱插拔 ----------
    def rescan(self, force: bool = False) -> dict[str, list[str]]:
        """回傳有變動的資料夾名稱 {"added", "updated", "removed", "failed"}；沒有變動回傳空 dict。"""
        changes: dict[str, list[str]] = {"added": [], "updated": [], "removed": [], "failed": []}
        voices = dict(self.voices)
        seen: set[str] = set()
        try:
            entries = sorted(p for p in self.root.iterdir() if not p.name.startswith(IGNORED_PREFIXES))
        except OSError:
            entries = []
        for entry in entries:
            if entry.is_file() and entry.suffix.lower() == ".zip":
                seen.add(entry.name)
                self._dropped_zip(entry, voices, changes, force)
                continue
            if not entry.is_dir():
                continue
            key = entry.name
            seen.add(key)
            sig = _signature(entry)
            if self._applied.get(key) == sig:
                self._pending.pop(key, None)
                continue
            if not force and self._pending.get(key) != sig:
                self._pending[key] = sig          # 剛變動，下一次掃描內容沒變再套用
                continue
            self._pending.pop(key, None)
            self._applied[key] = sig
            try:
                v = load_voice(entry)
            except Exception as e:  # noqa: BLE001 — 一個資料夾壞掉不能影響其他聲音
                if self.problems.get(key) != str(e):
                    changes["failed"].append(key)
                self.problems[key] = str(e)
                if voices.pop(key, None):
                    changes["removed"].append(key)
                continue
            self.problems.pop(key, None)
            self._apply_override(v)
            changes["updated" if key in voices else "added"].append(key)
            voices[key] = v
        for key in [k for k in {*self._applied, *self._pending, *self.problems} if k not in seen]:
            self._applied.pop(key, None)
            self._pending.pop(key, None)
            self.problems.pop(key, None)
            if voices.pop(key, None):
                changes["removed"].append(key)
        self.voices = voices                      # 整個換掉，其他執行緒不會讀到改到一半的 dict
        if self.current_key not in voices:
            self.current_key = next(iter(voices), None)
        return changes if any(changes.values()) else {}

    def _dropped_zip(self, zip_path: Path, voices: dict, changes: dict, force: bool):
        name = zip_path.name
        sig = _signature_file(zip_path)
        if self._applied.get(name) == sig:
            return                                # 之前失敗過、檔案沒變，不重試
        if not force and self._pending.get(name) != sig:
            self._pending[name] = sig             # 可能還在下載或複製
            return
        self._pending.pop(name, None)
        try:
            key = import_zip(zip_path, self.root, trash_dir=self.trash_dir)
        except FileExistsError as e:
            self._applied[name] = sig
            self.problems[name] = f"已經有一個叫 {e.args[0]} 的聲音。要取代的話，從介面的「匯入」選這個檔案"
            changes["failed"].append(name)
            return
        except Exception as e:  # noqa: BLE001
            self._applied[name] = sig
            self.problems[name] = str(e)
            changes["failed"].append(name)
            return
        self.problems.pop(name, None)
        self._applied.pop(name, None)
        zip_path.unlink(missing_ok=True)
        v = load_voice(self.root / key)
        self._apply_override(v)
        self._applied[key] = _signature(self.root / key)
        voices[key] = v
        changes["added"].append(key)

    def import_zip(self, zip_path: Path, *, replace: bool = False, name_hint: str | None = None) -> str:
        """介面上傳的聲音包：立刻解壓並載入，回傳名字。"""
        key = import_zip(zip_path, self.root, replace=replace, trash_dir=self.trash_dir, name_hint=name_hint)
        self._applied.pop(key, None)              # 強制重新載入（取代時內容不同）
        self.rescan(force=True)
        return key

    # ---------- 刪除與復原 ----------
    def trash(self, key: str) -> str:
        """把聲音的資料夾移到 data/trash，回傳可以用來復原的 id。"""
        src = self.root / key
        if key not in self.voices and key not in self.problems or not src.is_dir():
            raise KeyError(key)
        self.trash_dir.mkdir(parents=True, exist_ok=True)
        tid = f"{key}~{_stamp()}"
        _move_to_trash(src, self.trash_dir / tid)
        self.rescan(force=True)
        return tid

    def restore(self, tid: str) -> str:
        if not tid or any(c in tid for c in "/\\") or ".." in tid or "~" not in tid:
            raise KeyError(tid)
        src = self.trash_dir / tid
        key = tid.rsplit("~", 1)[0]
        if not src.is_dir():
            raise KeyError(tid)
        if (self.root / key).exists():
            raise FileExistsError(key)
        shutil.move(str(src), str(self.root / key))
        self.rescan(force=True)
        return key

    # ---------- 改名（顯示名稱與資料夾名稱一起改） ----------
    def rename(self, key: str, name: str) -> str:
        """把聲音改名：voices/<舊>/ 改成 voices/<新>/、voice.yaml 的 name 一起改，
        overrides.json 裡的音高、快捷鍵跟著搬。回傳新的 key（＝新名字）。
        資料夾被別的程式開著時丟 PermissionError；名字被用掉丟 FileExistsError(名字)。"""
        if key not in self.voices:
            raise KeyError(f"沒有這個聲音：{key}")
        name = " ".join(str(name or "").split())
        if not name:
            raise ValueError("名字不能是空的")
        if len(name) > NAME_MAX:
            raise ValueError(f"名字最多 {NAME_MAX} 個字")
        bad = "".join(sorted({c for c in name if c in BAD_KEY_CHARS or ord(c) < 32}))
        if bad:
            raise ValueError(f"名字不能有這些符號：{' '.join(bad)}")
        new_key = _clean_key(name)
        if new_key != name:                     # 前後的 . 或開頭的 _ 會被去掉，資料夾名稱就跟名字對不起來
            raise ValueError("名字開頭不能是 _ 或 .，結尾不能是 .")
        old_dir, new_dir = self.root / key, self.root / new_key
        text = _yaml_with_name(old_dir, name)  # 先確定 voice.yaml 改得了，才動資料夾
        if new_key == key:
            if self.voices[key].name != name:
                _write_yaml(old_dir, text)
                self._reload_one(key, key)
            return key
        if new_key.casefold() != key.casefold() and (new_dir.exists() or new_key in self.problems):
            raise FileExistsError(new_key)
        try:
            old_dir.rename(new_dir)             # 只差大小寫時 NTFS 也能直接改
        except PermissionError as e:
            raise PermissionError("資料夾正在被別的程式使用（例如檔案總管開在這個資料夾裡），關掉再試一次") from e
        except OSError as e:
            raise ValueError(f"資料夾沒辦法改成「{name}」，換一個名字試試") from e
        _write_yaml(new_dir, text)
        data = self._read_overrides()
        for section in ("rvc", "hotkey"):
            sec = data.get(section) or {}
            if key in sec:
                sec[new_key] = sec.pop(key)
        if self.overrides_path and self.overrides_path.exists():
            self._write_overrides(data)
        self._reload_one(key, new_key)
        return new_key

    def _reload_one(self, old_key: str, new_key: str):
        v = load_voice(self.root / new_key)
        self._apply_override(v)
        for d in (self._applied, self._pending):
            d.pop(old_key, None)
        self._applied[new_key] = _signature(self.root / new_key)
        # 保留在名單裡的位置；整個換掉，其他執行緒不會讀到改到一半的 dict
        self.voices = {(new_key if k == old_key else k): (v if k == old_key else x) for k, x in self.voices.items()}
        if self.current_key == old_key:
            self.current_key = new_key

    def export(self, key: str, out_dir: Path) -> Path:
        if key not in self.voices:
            raise KeyError(key)
        return export_zip(self.root / key, Path(out_dir) / f"{key}.zip")

    # ---------- 介面調整的 RVC 參數 ----------
    def _read_overrides(self) -> dict:
        if not self.overrides_path or not self.overrides_path.exists():
            return {}
        try:
            return json.loads(self.overrides_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _apply_override(self, v: Voice):
        data = self._read_overrides()
        rvc = (data.get("rvc") or {}).get(v.key)
        if rvc:
            v.rvc.update({k: val for k, val in rvc.items() if k in RVC_DEFAULTS})
        hk = data.get("hotkey") or {}
        if v.key in hk:                           # 介面上改過（空字串＝刻意不要快捷鍵）
            v.hotkey = norm_hotkey(hk[v.key]) or None

    def save_overrides(self):
        if not self.overrides_path:
            return
        data = self._read_overrides()
        rvc = data.setdefault("rvc", {})          # 保留暫時被移走的聲音的設定
        rvc.update({k: v.rvc for k, v in self.voices.items() if v.has_rvc})
        self._write_overrides(data)

    def _write_overrides(self, data: dict):
        if not self.overrides_path:
            return
        self.overrides_path.parent.mkdir(parents=True, exist_ok=True)
        self.overrides_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------- 快捷鍵（介面上改的存在 overrides.json，不改 voice.yaml） ----------
    def set_hotkey(self, key: str, hotkey: str | None):
        v = self.voices[key]
        v.hotkey = norm_hotkey(hotkey) or None
        data = self._read_overrides()
        data.setdefault("hotkey", {})[key] = v.hotkey or ""
        self._write_overrides(data)

    def auto_hotkeys(self, reserved, new=None) -> list[str]:
        """沒有快捷鍵、或跟別人撞到的聲音，配下一個沒人用的鍵；回傳改到的聲音。
        已經在用的鍵優先留給舊的聲音（new 以外的），新加進來的才讓；介面上清掉的（空字串）不補。"""
        cleared = {k for k, val in (self._read_overrides().get("hotkey") or {}).items() if not val}
        used = {norm_hotkey(r) for r in reserved if r}
        new = set(self.voices) if new is None else set(new)
        order = [k for k in self.voices if k not in new] + [k for k in self.voices if k in new]
        need = []
        for k in order:
            v = self.voices[k]
            if v.hotkey and v.hotkey not in used:
                used.add(v.hotkey)
            elif v.hotkey or k not in cleared:
                need.append(k)
        changed = []
        for k in need:
            hk = next_free_hotkey(used)
            if hk is None:
                break
            used.add(hk)
            self.set_hotkey(k, hk)
            changed.append(k)
        return changed


# ---------- 匯入與匯出（.zip 聲音包） ----------
def import_zip(zip_path: Path, root: Path, *, replace: bool = False, trash_dir: Path | None = None,
               name_hint: str | None = None) -> str:
    """把聲音包解壓到 root/<名字>/，回傳名字。

    接受兩種結構：zip 裡有一層資料夾（alice/voice.yaml…），或檔案直接放在最上層（名字用 zip 檔名）。
    先解壓到暫存資料夾驗證過才放進去；名字已存在且 replace=False 時丟 FileExistsError(名字)。
    """
    root = Path(root)
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as e:
        raise ValueError("這不是有效的 .zip 檔，可能沒下載完整") from e
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir() and "__MACOSX" not in i.filename
                 and not PurePosixPath(i.filename).name.startswith(".")]
        if not infos:
            raise ValueError("壓縮檔是空的")
        if sum(i.file_size for i in infos) > MAX_ZIP_BYTES:
            raise ValueError("壓縮檔解開後超過 8 GB，不像是聲音包")
        parts = [PurePosixPath(i.filename.replace("\\", "/")).parts for i in infos]
        for p in parts:
            if not p or p[0] == "/" or ".." in p or ":" in p[0]:
                raise ValueError(f"壓縮檔裡有不安全的路徑：{'/'.join(p)}")
        tops = {p[0] for p in parts}
        nested = len(tops) == 1 and all(len(p) > 1 for p in parts)
        key = _clean_key(next(iter(tops)) if nested else (name_hint or Path(zip_path).stem))
        tmp = root / f"_incoming-{os.getpid()}-{_stamp()}"
        try:
            for info, p in zip(infos, parts):
                dst = tmp.joinpath(*(p[1:] if nested else p))
                dst.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(dst, "wb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
            try:
                load_voice(tmp)                    # 先驗證，壞掉的包不會進到 voices/
            except FileNotFoundError as e:
                raise ValueError(f"聲音包不完整：{e}") from e
            dest = root / key
            if dest.exists():
                if not replace:
                    raise FileExistsError(key)
                trash = Path(trash_dir) if trash_dir else root.resolve().parent / "data" / "trash"
                trash.mkdir(parents=True, exist_ok=True)
                _move_to_trash(dest, trash / f"{key}~{_stamp()}")
            tmp.rename(dest)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
    return key


def export_zip(folder: Path, out_path: Path) -> Path:
    """把聲音的資料夾打包成 zip（裡面有一層同名資料夾），給別人匯入用。"""
    folder, out_path = Path(folder), Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".part")
    # 模型檔幾乎壓不小，用 ZIP_STORED 省時間
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
        for f in sorted(folder.rglob("*")):
            if f.is_file():
                zf.write(f, f"{folder.name}/{f.relative_to(folder).as_posix()}")
    tmp.replace(out_path)
    return out_path
