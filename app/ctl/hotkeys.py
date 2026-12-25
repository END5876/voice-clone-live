"""快捷鍵：全域與每個聲音的快捷鍵、自動配、介面上修改、錄新鍵時暫停。"""
from __future__ import annotations

import time
import traceback

GLOBAL_HOTKEYS = ("ptt_key", "toggle_mode", "next_voice", "toggle_raw", "cancel", "toggle_rewrite")   # 介面上的順序

class HotkeysMixin:
    # ================= 快捷鍵 =================
    def global_hotkeys(self) -> dict:
        c = self.cfg
        return {"ptt_key": c.segmenter.ptt_key, **c.hotkeys.model_dump()}

    def _set_global_hotkey(self, name: str, key: str):
        if name == "ptt_key":
            self.cfg.segmenter.ptt_key = key
        else:
            setattr(self.cfg.hotkeys, name, key)

    def assign_hotkeys(self, new=None):
        """沒有快捷鍵或跟別人撞到的聲音，自動往後配（F1–F12 → Ctrl+F1… ），存在 overrides.json。"""
        changed = self.voices.auto_hotkeys(self.global_hotkeys().values(), new=new)
        for k in changed:
            v = self.voices.voices[k]
            self.log("info", f"{v.name} 的快捷鍵設成 {v.hotkey.upper()}")
        return changed

    def hotkey_owner(self, key: str, *, skip: str = "") -> str | None:
        """這個鍵已經給了誰（顯示用的名字）；skip 是正在改的那一個（"global:名稱" 或 "voice:key"）。"""
        for n, k in self.global_hotkeys().items():
            if k and k == key and f"global:{n}" != skip:
                return HOTKEY_LABELS[n]
        for v in self.voices.voices.values():
            if v.hotkey and v.hotkey == key and f"voice:{v.key}" != skip:
                return v.name
        return None

    def set_hotkey(self, target: str, key: str):
        """介面上改快捷鍵。target：「global:toggle_mode」或「voice:<聲音資料夾名>」；key 空字串＝不要快捷鍵。"""
        from ..voices import norm_hotkey
        key = norm_hotkey(key)
        kind, _, name = str(target).partition(":")
        if kind == "global":
            if name not in GLOBAL_HOTKEYS:
                raise ValueError(f"未知的快捷鍵：{name}")
            if not key and name == "ptt_key":
                raise ValueError("按住說話一定要有一個鍵")
        elif kind == "voice":
            if name not in self.voices.voices:
                raise ValueError("找不到這個聲音，可能剛被刪掉")
        else:
            raise ValueError(f"未知的快捷鍵：{target}")
        if key:
            _check_hotkey(key)
            owner = self.hotkey_owner(key, skip=target)
            if owner:
                raise ValueError(f"{key.upper()} 已經給了「{owner}」，先把那邊改掉")
        with self._voice_lock:
            if kind == "global":
                self._set_global_hotkey(name, key)
                self._save_prefs()
            else:
                self.voices.set_hotkey(name, key)
        if self.on_hotkeys_changed:
            try:
                self.on_hotkeys_changed()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        self.push_state()

    def set_hotkeys_enabled(self, on: bool):
        """全部開啟或停用快捷鍵（包含按住說話鍵；介面上的按鈕照樣能用）。"""
        on = bool(on)
        changed = on != self.hotkeys_enabled
        self.hotkeys_enabled = on
        self.segmenter.hotkeys_enabled = on
        if changed:
            self._save_prefs()
            if self.on_hotkeys_changed:
                try:
                    self.on_hotkeys_changed()
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
            self.log("info", "已開啟全部快捷鍵" if on else "已停用全部快捷鍵")
            self.push_state()

    def pause_hotkeys(self, on: bool):
        """錄新快捷鍵時先停用全部快捷鍵；網頁關掉沒通知的話 20 秒後自己恢復。"""
        self._hotkeys_paused_until = time.monotonic() + 20 if on else 0.0

    @property
    def hotkeys_paused(self) -> bool:
        return time.monotonic() < self._hotkeys_paused_until


HOTKEY_LABELS = {"ptt_key": "按住說話", "toggle_mode": "切換模式", "next_voice": "換下一個聲音",
                 "toggle_raw": "原始聲音開關",
                 "cancel": "停止播放", "toggle_rewrite": "AI 整理句子開關"}


def _check_hotkey(key: str):
    """keyboard 認不得的鍵名先擋下來（沒裝 keyboard 的環境就不檢查）。"""
    try:
        import keyboard
    except Exception:  # noqa: BLE001
        return
    try:
        keyboard.parse_hotkey(key)
    except (ValueError, KeyError) as e:
        raise ValueError(f"這個鍵不能當快捷鍵：{key.upper()}") from e
