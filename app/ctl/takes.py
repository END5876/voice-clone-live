"""存成音檔：語音克隆整段合成的句子、即時變聲錄好的一段，存進 data/takes 給使用者下載。"""
from __future__ import annotations

import re
import shutil
import time
import traceback

import numpy as np

class TakesMixin:
    # ================= 存成音檔 =================
    def _save_clone_take(self, sr: int, pcm: np.ndarray, text: str, voice, seq: int):
        """Pipeline 的 TTS 執行緒呼叫：語音克隆整段合成好的一句，存起來給使用者下載。"""
        from ..sounds import NAME_MAX, write_wav
        if self.takes is None:
            return
        tmp = self.takes.tmp_path()
        try:
            write_wav(tmp, sr, pcm)
            name = " ".join(text.split())[:NAME_MAX] or "音檔"
            item = self.takes.add(tmp, name, voice.name if voice else "", voice_key=voice.key if voice else "",
                                  kind="clone", text=text)
        finally:
            tmp.unlink(missing_ok=True)
        self.log("saved", f"已存成音檔（{item['seconds']:.1f} 秒）", seq=seq, take=item["id"],
                 seconds=item["seconds"], voice=item["voice"])
        self.push_state()

    def _record_rvc(self, utt):
        """即時變聲「存成音檔」：錄好的一段排進背景工作，用目前的聲音整段轉換（品質比即時的好）。"""
        from ..sounds import write_wav
        if self.takes is None:
            return
        v = self.voices.current
        if not v or not v.has_rvc:
            self.log("error", "目前的聲音沒有即時變聲模型，換一個聲音再錄")
            return
        # 實測：耳機麥克風按了靜音時錄到的峰值約 0.00001，不擋的話引擎只會說「沒有聲音，或太短」，看不出是麥克風的問題
        if not np.abs(utt.audio).max() > 1e-3:
            self.log("error", f"錄到的 {utt.duration:.0f} 秒都是靜音，沒有轉換。檢查麥克風是不是靜音了"
                              "（耳機上的靜音鍵、收起來的麥克風桿），或到「設定 → 裝置」換一支麥克風")
            return
        src = self.takes.tmp_path()
        write_wav(src, self.cfg.audio.sample_rate, utt.audio)
        name = f"錄音 {time.strftime('%H.%M.%S')}"
        self.takes_pending += 1
        self.log("info", f"錄好了（{utt.duration:.1f} 秒），用 {v.name} 的聲音轉換中")
        self.push_state()
        self._job(self._run_take_rvc, src, v.key, name)

    def _run_take_rvc(self, src: Path, key: str, name: str):
        dst = self.takes.tmp_path()
        try:
            v = self.voices.voices.get(key)
            if v is None or not v.has_rvc:
                raise ValueError("錄音用的聲音已經不在了")
            self._load_rvc_voice(key)
            info = self.rvc.convert(src, dst)
            item = self.takes.add(dst, name, v.name, voice_key=key, pitch=info.get("pitch"), src=src, kind="rvc")
            self.log("info", f"已存成音檔「{item['name']}」（{item['seconds']:.1f} 秒）")
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            text = re.sub(r"^(ValueError|FileNotFoundError|RuntimeError|RVCError): ", "", str(e))
            self.log("error", f"錄音轉換失敗：{text}")
        finally:
            self.takes_pending = max(0, self.takes_pending - 1)
            for f in (dst, src):        # 成功時 src 已經搬進去當原始音檔
                f.unlink(missing_ok=True)
            self._restore_live_voice()

    def take_to_sound(self, tid: str) -> dict:
        """把產生的音檔複製一份到音效板（變成一顆可以播到 Discord 的按鈕）。"""
        if self.sounds is None or self.takes is None:
            raise ValueError("音效板沒有啟用")
        d = self.takes.get(tid)
        src = self.takes.src_path(tid)
        tmp_src = None
        if src is not None:                     # 即時變聲的錄音：原始錄音一起帶過去，之後可以調整音高
            tmp_src = self.sounds.tmp_path(src.suffix)
            shutil.copyfile(src, tmp_src)
        try:
            item = self.sounds.add(self.takes.path(tid), d["name"], d.get("voice", ""), voice_key=d.get("voice_key", ""),
                                   pitch=d.get("pitch"), src=tmp_src, kind=d.get("kind", ""))
        finally:
            if tmp_src is not None:
                tmp_src.unlink(missing_ok=True)
        self.push_state()
        return item

    def delete_take(self, tid: str) -> dict:
        d = self.takes.remove(tid)
        self.push_state()
        return d

    def restore_take(self, tid: str) -> dict:
        d = self.takes.restore(tid)
        self.push_state()
        return d
