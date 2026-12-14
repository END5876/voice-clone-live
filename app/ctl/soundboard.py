"""音效板：從網址下載、上傳的來源 → 草稿（一次轉好幾個聲音版本、試聽）→ 加入；播放、版本、改名、刪除。"""
from __future__ import annotations

import re
import shutil
import threading
import time
import traceback
from pathlib import Path

import numpy as np

UVR_MODEL = "HP5_only_main_vocal"   # 去背景聲用的 UVR5 模型（跟 rvc_bridge/rvc_server.py 的同名常數一致）


def clamp_pitch(pitch) -> int | None:
    """音效的音高夾在 ±24；None（照聲音的設定）照樣回傳 None。"""
    return None if pitch is None else max(-24, min(24, int(pitch)))


def parse_time(v, label: str = "時間") -> float | None:
    """新增音效的片段時間：接受秒數（"75"、"7.5"）或「分:秒」「時:分:秒」（"1:15"、"1:02:03"）。空的回傳 None。"""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, (int, float)):
        sec = float(v)
    else:
        parts = v.strip().replace("：", ":").split(":")
        try:
            if len(parts) > 3 or any(not p.strip() for p in parts):
                raise ValueError
            sec = 0.0
            for p in parts:
                sec = sec * 60 + float(p)
        except ValueError:
            raise ValueError(f"{label}看不懂，寫成 1:23 或 83（秒）") from None
    if sec < 0 or sec != sec:
        raise ValueError(f"{label}不能是負的")
    return sec


class SoundboardMixin:
    # ================= 轉換音檔 =================
    def tool_status(self) -> dict:
        """音效板的選用工具在不在：url = yt-dlp（從網址新增）、uvr = UVR5 模型（去掉背景音樂）。"""
        from .. import ytdl
        uvr = Path(self.cfg.engines.rvc_dir) / "assets" / "uvr5_weights" / f"{UVR_MODEL}.pth"
        return {"url": ytdl.exe() is not None, "uvr": uvr.is_file()}

    def convert_url(self, url: str, work):
        """從網址新增音效，第一步：yt-dlp 只下載聲音（自己的執行緒，不卡住換聲音）。
        下載好之後狀態變成 ready，等使用者在介面上裁剪、試聽，再呼叫 convert_source() 轉換。"""
        from .. import ytdl
        if self.convert_state.get("state") == "running":
            raise ValueError("上一個音檔還在轉換，等它做完再試")
        url = (url or "").strip()
        if not ytdl.is_url(url):
            raise ValueError("這不是網址，貼 http 開頭的影片網址")
        if not self.tool_status()["url"]:
            raise ValueError("缺少下載工具（engines\\yt-dlp\\yt-dlp.exe），把整包重新解壓一次")
        self._drop_source()
        self._drop_draft()
        self._convert_seq += 1
        self.convert_state = {"state": "running", "id": self._convert_seq, "name": url, "started": time.time(),
                              "stage": "download", "progress": 0, "title": True}
        self.log("info", "開始下載影片的聲音")
        self.push_state()
        threading.Thread(target=self._run_download, args=(url, Path(work), self._convert_seq),
                         name="ytdl", daemon=True).start()

    def _run_download(self, url: str, work: Path, seq: int):
        from .. import ytdl
        last = [0.0]

        def progress(p: float):
            if self.convert_state.get("id") != seq or time.time() - last[0] < 0.5:
                return
            last[0] = time.time()
            self.convert_state = {**self.convert_state, "progress": round(p, 1)}
            self.push_state()

        try:
            path, title, duration = ytdl.download(url, work, progress,
                                                  log=lambda t: print("[yt-dlp]", t, flush=True))
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, ytdl.DownloadError):
                traceback.print_exc()
            text = str(e) if isinstance(e, ytdl.DownloadError) else f"下載失敗：{e}"
            if self.convert_state.get("id") == seq:
                self.convert_state = {**self.convert_state, "state": "fail", "text": text}
            self.log("error", text)
            self.push_state()
            return
        if self.convert_state.get("id") != seq:
            path.unlink(missing_ok=True)
            return
        self._source = path
        self.convert_state = {"state": "ready", "id": seq, "name": title, "duration": duration, "title": True,
                              "src_id": f"{seq}-{path.suffix.lstrip('.')}"}
        self.log("info", f"下載好了：「{title}」，選好要哪一段再加入")
        self.push_state()

    def source_path(self) -> Path | None:
        """下載（或上傳）好、等裁剪的音檔（介面畫波形、試聽用）；已經開始轉換的草稿也算（回去改片段時用）。"""
        d = self.draft
        if d is not None and not d["target"] and d["src"].is_file():
            return d["src"]
        return self._ready_source()

    def _ready_source(self) -> Path | None:
        p = self._source
        return p if self.convert_state.get("state") == "ready" and p and p.is_file() else None

    def discard_source(self):
        """不要了：刪掉下載好、還沒轉換的音檔，和還沒加入的草稿。"""
        if self.convert_state.get("state") == "ready":
            self.convert_state = {}
        self._drop_source()
        self._drop_draft()
        self.push_state()

    def set_source(self, path, name: str):
        """上傳的音檔：跟網址下載好的一樣，狀態變 ready，等介面上裁剪（GET /api/convert/source 拿得到）。"""
        if self.convert_state.get("state") == "running" or self._draft_busy():
            raise ValueError("上一個音檔還在轉換，等它做完再試")
        path = Path(path)
        if self._source is not None and self._source != path:
            self._drop_source()
        self._drop_draft()
        self._convert_seq += 1
        self._source = path
        self.convert_state = {"state": "ready", "id": self._convert_seq, "name": Path(name).stem or name,
                              "src_id": f"{self._convert_seq}-{path.suffix.lstrip('.')}"}
        self.push_state()

    # ================= 新增音效的草稿：一次轉好幾個聲音、試聽，滿意了才加入 =================
    # 來源（下載或上傳好的音檔，或既有音效留著的原始音檔）放在 sounds/_draft/；剪片段、去背景聲只做一次（pre.wav），
    # 每個聲音版本都拿它轉。轉換排進 _jobs，一個一個做；改了音高或多勾一個聲音，已經轉好的照樣留著。
    def _draft_busy(self) -> bool:
        d = self.draft
        return bool(d and d["busy"])

    def draft_view(self) -> dict | None:
        d = self.draft
        if d is None:
            return None
        with self._draft_lock:
            return {"id": d["id"], "name": d["name"], "target": d["target"], "replace": d["replace"],
                    "duration": d.get("duration"), "busy": d["busy"], "stage": d.get("stage", ""),
                    "start": d["prep"][0] if d["prep"] else None, "end": d["prep"][1] if d["prep"] else None,
                    "uvr": bool(d["prep"] and d["prep"][2]), "error": d.get("error", ""),
                    "items": [{k: it.get(k) for k in ("n", "voice", "voice_key", "pitch", "raw", "state", "text",
                                                     "seconds")} for it in d["items"]]}

    def _draft_dir(self) -> Path:
        return self.sounds.root / "_draft"

    def _new_draft(self, src: Path, name: str, *, target: str | None = None, replace: str | None = None,
                   duration=None) -> dict:
        """建立草稿：來源檔搬（或複製）進 sounds/_draft/。"""
        self._drop_draft()
        work = self._draft_dir()
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        ext = src.suffix.lower()
        dst = work / ("src" + (ext if ext.isascii() and len(ext) <= 6 else ""))
        if target:
            shutil.copyfile(src, dst)
        else:
            shutil.move(str(src), dst)
        self._draft_seq += 1
        self.draft = {"id": self._draft_seq, "name": name, "target": target, "replace": replace, "src": dst,
                      "work": work, "pre": None, "prep": None, "items": [], "busy": False, "next": 0,
                      "duration": duration}
        return self.draft

    def _drop_draft(self):
        with self._draft_lock:
            d, self.draft = self.draft, None
        if d is not None:
            shutil.rmtree(d["work"], ignore_errors=True)

    def draft_from_sound(self, sid: str, vid: str | None = None):
        """既有的音效再加聲音版本（vid 是 None），或重新轉換某個版本（vid）：來源是當初留下來的原始音檔，不用再剪。"""
        if self.sounds is None:
            raise ValueError("音效板沒有啟用")
        if self.convert_state.get("state") == "running" or self._draft_busy():
            raise ValueError("上一個音檔還在轉換，等它做完再試")
        d = self.sounds.get(sid)
        src = self.sounds.src_path(sid)
        if src is None:
            raise ValueError("這個音效沒有留原始音檔（比較早的版本加的），把原本的音檔重新加入一次")
        v = self.sounds.version(sid, vid) if vid is not None else None
        with self._draft_lock:
            dr = self._new_draft(src, d["name"], target=sid, replace=vid)
            if v is not None:      # 原本的版本先放進去，介面上可以先聽、跟重轉的比較
                out = dr["work"] / "item-0.wav"
                shutil.copyfile(self.sounds.path(sid, vid), out)
                dr["items"] = [{"n": 0, "voice": v.get("voice", ""), "voice_key": v.get("voice_key", ""),
                                "pitch": v.get("pitch"), "raw": bool(v.get("raw")), "state": "done",
                                "seconds": v.get("seconds"), "out": out}]
                dr["next"] = 1
        self.push_state()

    def draft_convert(self, start=None, end=None, uvr: bool = False, items=()):
        """草稿要哪些聲音版本：items = [{voice: 聲音 key（"" ＝原聲、不變聲）, pitch}]。
        同一個聲音、同一個音高已經轉好的留著；沒選的丟掉；新的排隊轉換。片段或去背景聲改了就全部重做。"""
        if self.sounds is None:
            raise ValueError("音效板沒有啟用")
        if self.convert_state.get("state") == "running":
            raise ValueError("影片還在下載，等它好了再試")
        want = []
        for it in items or ():
            key = str((it or {}).get("voice") or "")
            if any(w[0] == key for w in want):
                continue
            if key:
                v = self.voices.voices.get(key)
                if v is None:
                    raise ValueError("找不到這個聲音，可能已經刪掉了")
                if not v.has_rvc:
                    raise ValueError(f"「{v.name}」沒有即時變聲模型，不能用來轉換音效")
                p = it.get("pitch")
                try:
                    pitch = clamp_pitch(v.rvc.get("pitch", 0) if p is None else int(p))
                except (TypeError, ValueError):
                    raise ValueError("音高要是 −24 到 +24 的整數") from None
                want.append((key, pitch, v.name))
            else:
                want.append(("", None, ""))
        if not want:
            raise ValueError("至少選一個聲音")
        with self._draft_lock:
            d = self.draft
            if d is not None and d["target"]:
                prep = None                       # 既有音效的原始音檔已經剪好、去好背景聲
            else:                                 # 先檢查完再建立草稿，檢查不過時來源照樣留著
                start = parse_time(start, "開始時間")
                end = parse_time(end, "結束時間")
                if start is not None and end is not None and end <= start:
                    raise ValueError("結束時間要比開始時間晚")
                if uvr and not self.tool_status()["uvr"]:
                    raise ValueError("缺少去背景聲的模型（engines\\rvc\\assets\\uvr5_weights），把整包重新解壓一次")
                prep = (start, end, bool(uvr)) if (start is not None or end is not None or uvr) else None
            if d is None:
                src = self._ready_source()
                if src is None:
                    raise ValueError("音檔不見了，重新選一次")
                st = self.convert_state
                name = st.get("name") or src.name
                d = self._new_draft(src, name, duration=st.get("duration"))
                self._source = None
                self.convert_state = {}
            if prep != d["prep"]:                 # 片段改了：之前轉好的都不能用
                for it in d["items"]:
                    if it.get("out"):
                        it["out"].unlink(missing_ok=True)
                if d["pre"]:
                    d["pre"].unlink(missing_ok=True)
                d.update(prep=prep, pre=None, items=[])
            old = {(it["voice_key"], it["pitch"]): it for it in d["items"]}
            new = []
            for key, pitch, name in want:
                it = old.pop((key, pitch), None)
                if it is None or it["state"] == "fail":
                    it = {"n": d["next"], "voice": name, "voice_key": key, "pitch": pitch, "raw": not key,
                          "state": "queued"}
                    d["next"] += 1
                new.append(it)
            for it in old.values():
                if it.get("out"):
                    it["out"].unlink(missing_ok=True)
            d["items"] = new
            d["error"] = ""
            start_job = not d["busy"] and any(it["state"] == "queued" for it in new)
            if start_job:
                d["busy"] = True
        if start_job:
            n = sum(it["state"] == "queued" for it in new)
            self.log("info", f"開始轉換「{d['name']}」的 {n} 個聲音版本" + ("，轉換時即時變聲會暫停" if any(
                it["state"] == "queued" and not it["raw"] for it in new) else ""))
            self._job(self._run_draft, d["id"])
        self.push_state()

    def _run_draft(self, did: int):
        from ..sounds import RAW_SR, decode_audio, write_wav
        used_rvc = False
        try:
            while True:
                with self._draft_lock:
                    d = self.draft
                    if d is None or d["id"] != did:
                        return
                    it = next((x for x in d["items"] if x["state"] == "queued"), None)
                    if it is None:
                        return
                    it["state"] = "running"
                    need_pre = d["prep"] is not None and d["pre"] is None
                    d["stage"] = "prep" if need_pre else "convert"
                    src, prep, work = d["src"], d["prep"], d["work"]
                self.push_state()
                out = work / f"item-{it['n']}.wav"
                try:
                    if need_pre:
                        pre = self._draft_prepare(src, prep, work)
                        with self._draft_lock:
                            if self.draft is d and d["prep"] == prep:
                                d["pre"] = pre
                            d["stage"] = "convert"
                        self.push_state()
                    inp = d["pre"] or src
                    if it["raw"]:
                        x = decode_audio(inp)
                        write_wav(out, RAW_SR, x / max(1.0, float(np.abs(x).max())))
                        secs = round(len(x) / RAW_SR, 2)
                    else:
                        used_rvc = True
                        self._load_rvc_voice(it["voice_key"])
                        info = self.rvc.convert(inp, out, it["pitch"])
                        secs = info.get("seconds")
                except Exception as e:  # noqa: BLE001
                    if not isinstance(e, ValueError):
                        traceback.print_exc()
                    text = re.sub(r"^(ValueError|FileNotFoundError|RuntimeError|RVCError): ", "", str(e))
                    self.log("error", f"轉換「{it['voice'] or '原聲'}」失敗：{text}")
                    with self._draft_lock:
                        it.update(state="fail", text=text)
                        if need_pre and self.draft is d:      # 剪片段／去背景聲失敗：其他的也做不了
                            for x in d["items"]:
                                if x["state"] == "queued":
                                    x.update(state="fail", text=text)
                            d["error"] = text
                    out.unlink(missing_ok=True)
                else:
                    with self._draft_lock:
                        if self.draft is d and any(x is it for x in d["items"]):
                            it.update(state="done", seconds=secs, out=out)
                        else:                                 # 轉換中被取消勾選或整個不要了
                            out.unlink(missing_ok=True)
                self.push_state()
        finally:
            with self._draft_lock:
                d = self.draft
                if d is not None and d["id"] == did:
                    d["busy"] = False
                    d["stage"] = ""
            if used_rvc:
                self._restore_live_voice()
            self.push_state()

    def _draft_prepare(self, src: Path, prep: tuple, work: Path) -> Path:
        """剪片段（＋去背景聲），寫成 pre.wav，之後每個聲音版本都拿它轉，加入音效板時當原始音檔留著。"""
        from ..sounds import RAW_SR, decode_audio, write_wav
        start, end, uvr = prep
        pre = work / "pre.wav"
        if uvr:          # 去背景聲要用變聲引擎（UVR5 在引擎那邊）
            self._connect_rvc()
            self.rvc.prepare(src, pre, start=start, end=end, uvr=True)
        else:
            x = decode_audio(src, start, end)
            write_wav(pre, RAW_SR, x / max(1.0, float(np.abs(x).max())))
        return pre

    def draft_file(self, n: int) -> Path:
        with self._draft_lock:
            d = self.draft
            it = d and next((x for x in d["items"] if x["n"] == n and x["state"] == "done"), None)
            if not it or not it["out"].is_file():
                raise KeyError("這個聲音版本還沒轉好")
            return it["out"]

    def draft_commit(self, keep=None, name: str | None = None) -> dict:
        """把草稿裡勾選的版本存進音效板：新的音效、既有音效多幾個版本，或換掉原本的某個版本。"""
        from ..sounds import clean_name
        with self._draft_lock:
            d = self.draft
            if d is None:
                raise ValueError("沒有要加入的音效，重新新增一次")
            if d["busy"]:
                raise ValueError("還在轉換，等它做完再加入")
            keep = None if keep is None else {int(k) for k in keep}
            its = [it for it in d["items"] if it["state"] == "done" and (keep is None or it["n"] in keep)]
            if not its:
                raise ValueError("至少留一個聲音版本")
            self.draft = None
        try:
            sid = d["target"]
            if sid and d["replace"] is not None:
                it = its[0]
                if self.fx_playing == sid:
                    self.stop_sound()
                self.sounds.replace_audio(sid, it["out"], it["pitch"], voice=it["voice"], voice_key=it["voice_key"],
                                          vid=d["replace"], raw=it["raw"])
            else:
                first = 0
                if not sid:
                    it = its[0]
                    keep_src = d["pre"] if d["pre"] and d["pre"].is_file() else d["src"]
                    extra = {"raw": True} if it["raw"] else {}
                    sound = self.sounds.add(it["out"], clean_name(name or d["name"]), it["voice"],
                                            voice_key=it["voice_key"], pitch=it["pitch"], src=keep_src, **extra)
                    sid, first = sound["id"], 1
                for i, it in enumerate(its[first:]):
                    self.sounds.add_version(sid, it["out"], it["voice"], voice_key=it["voice_key"], pitch=it["pitch"],
                                            raw=it["raw"], select=bool(d["target"]) and i == 0)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            with self._draft_lock:
                if self.draft is None:
                    self.draft = d          # 存不進去：草稿留著，可以再試
            raise ValueError(f"存不進音效板：{e}") from e
        shutil.rmtree(d["work"], ignore_errors=True)
        s = self.sounds.get(sid)
        self.log("info", f"「{s['name']}」已" + ("換成新的版本" if d["replace"] is not None
                                                 else f"加入 {len(its)} 個聲音版本" if d["target"] else "加入音效板"))
        self.push_state()
        return {"sound": sid, "name": s["name"], "count": len(its), "replace": d["replace"] is not None,
                "added": bool(d["target"]) and d["replace"] is None}

    # ---------- 音效的聲音版本 ----------
    def select_sound_version(self, sid: str, vid: str):
        self.sounds.select_version(sid, vid)
        if self.fx_playing == sid:          # 正在播：換成這個版本從頭播
            self._start_sound(sid, 0.0)
        else:
            self.push_state()

    def delete_sound_version(self, sid: str, vid: str) -> dict:
        if self.fx_playing == sid and self.sounds.version(sid)["vid"] == vid:
            self.stop_sound()
        v = self.sounds.remove_version(sid, vid)
        self.push_state()
        return v

    def restore_sound_version(self, sid: str, vid: str) -> dict:
        v = self.sounds.restore_version(sid, vid)
        self.push_state()
        return v

    def _drop_source(self):
        if self._source is not None:
            self._source.unlink(missing_ok=True)
            self._source = None

    def _connect_rvc(self):
        if not self.rvc.connected:
            self._ensure_engine("rvc")
            try:
                self.rvc.connect()
            except Exception as e:
                self.backends["rvc"] = "down"
                raise RuntimeError(f"{e}，{self._engine_hint('rvc')}") from e

    def _load_rvc_voice(self, key: str):
        """轉換音檔用：確保 RVC 引擎連上、載入指定的聲音（不一定是目前選的）。"""
        self._connect_rvc()
        if self.rvc.loaded_key != key or not self.rvc.ready:
            self.rvc.load(self.voices.voices[key], out_sr=self.player.output_sr)

    def _restore_live_voice(self):
        """轉換時為了用別的聲音而換了模型：即時變聲模式下換回目前選的聲音。"""
        if self.mode == "rvc" and self.rvc.connected and self.rvc.loaded_key != self.voices.current_key:
            try:
                self._activate_rvc()
            except Exception as e:  # noqa: BLE001
                self.log("error", f"換回 {self.voices.current.name if self.voices.current else '目前的聲音'} 失敗：{e}")

    # ================= 音效板 =================
    def play_sound(self, sid: str):
        """播到送給 Discord 的輸出（側音開著自己也聽得到）。正在播同一個就停掉。"""
        if self.sounds is None:
            raise ValueError("音效板沒有啟用")
        if self.fx_playing == sid:
            self.stop_sound()
            return
        self._start_sound(sid, 0.0)

    def seek_sound(self, sid: str, pos: float):
        """時間軸：從第 pos 秒開始播；正在播同一個就直接跳過去。"""
        if self.sounds is None:
            raise ValueError("音效板沒有啟用")
        self.sounds.get(sid)
        if self.fx_playing == sid and self.player.seek_fx(pos):
            self.push_state()
        else:
            self._start_sound(sid, pos)

    def _start_sound(self, sid: str, pos: float):
        sr, pcm = self.sounds.load(sid)
        self.player.play_fx(sr, pcm, pos)
        self._fx_token += 1
        self.fx_playing = sid
        self.push_state()
        threading.Thread(target=self._watch_fx, args=(self._fx_token,), name="fx-watch", daemon=True).start()

    def _watch_fx(self, token: int):
        time.sleep(0.1)
        while self._fx_token == token and self.player.fx_playing:
            time.sleep(0.05)
        if self._fx_token == token and self.fx_playing:
            self.fx_playing = None
            self.push_state()

    def stop_sound(self):
        self._fx_token += 1
        self.player.stop_fx()
        if self.fx_playing:
            self.fx_playing = None
            self.push_state()

    def rename_sound(self, sid: str, name: str):
        self.sounds.rename(sid, name)
        self.push_state()

    def delete_sound(self, sid: str) -> dict:
        if self.fx_playing == sid:
            self.stop_sound()
        d = self.sounds.remove(sid)
        self.push_state()
        return d

    def restore_sound(self, sid: str) -> dict:
        d = self.sounds.restore(sid)
        self.push_state()
        return d
