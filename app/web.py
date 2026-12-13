"""網頁介面：FastAPI 提供 REST 操作與 WebSocket 即時推播。只聽 127.0.0.1。"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Body, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

from .audio_io import cable_setup_path

STATIC = Path(__file__).resolve().parent / "static"
ROOT = STATIC.parent.parent     # 專案資料夾（start.bat 所在）
MAX_CONVERT_BYTES = 500 * 1024 * 1024


def _msg(e: Exception) -> str:
    """KeyError 的 str() 會多一組引號，取出原本的訊息。"""
    return str(e.args[0]) if isinstance(e, KeyError) and e.args else str(e)


class EventHub:
    """執行緒安全地把事件廣播給所有 WebSocket 連線。"""

    def __init__(self):
        self.loop: asyncio.AbstractEventLoop | None = None
        self.clients: set[asyncio.Queue] = set()

    def publish(self, ev: dict):
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._fanout, ev)
        except RuntimeError:
            pass

    def _fanout(self, ev: dict):
        for q in list(self.clients):
            if q.qsize() < 500:
                q.put_nowait(ev)


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _host_ok(host: str | None, allowed) -> bool:
    """擋 DNS rebinding：別人的網站把自己的網域解析成 127.0.0.1 時，瀏覽器送來的 Origin 跟 Host 都是那個網域，
    兩個一樣，只看 Origin 會放行。介面一定是用 127.0.0.1 打開的，所以 Host 不是本機位址就拒絕。
    沒帶 Host 的是本機工具（HTTP/1.0），瀏覽器一定會帶，放行。"""
    if not host:
        return True
    name = urlparse("//" + host).hostname or ""
    return name.lower() in allowed


def _origin_ok(origin: str | None, host: str | None) -> bool:
    """只接受從本機介面自己發出的請求。瀏覽器跨站請求一定帶 Origin；沒帶的是本機工具或測試，放行。"""
    if not origin:
        return True
    netloc = urlparse(origin).netloc
    return netloc == host or netloc.split(":")[0] in ("127.0.0.1", "localhost") and \
        netloc.split(":")[-1] == (host or "").split(":")[-1]


def create_app(ctrl, hub: EventHub, data_dir: str | Path = "data", host: str | None = None) -> FastAPI:
    """host：config.yaml 的 web_host（不是 127.0.0.1 時也要接受用它連進來的）。"""
    @asynccontextmanager
    async def lifespan(_app):
        hub.loop = asyncio.get_running_loop()
        yield

    app = FastAPI(title="voice-clone-live", lifespan=lifespan)
    data_dir = Path(data_dir)
    allowed = {h.lower() for h in LOCAL_HOSTS} | ({host.lower()} if host and host not in ("0.0.0.0", "::") else set())

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        if not _host_ok(request.headers.get("host"), allowed):     # GET 也擋：狀態、匯出聲音都不能被別的網站讀走
            return JSONResponse({"ok": False, "error": "只接受從本機打開的介面"}, status_code=403)
        if request.method != "GET" and not _origin_ok(request.headers.get("origin"), request.headers.get("host")):
            return JSONResponse({"ok": False, "error": "不接受其他網站的請求"}, status_code=403)
        return await call_next(request)

    def run(fn, *args):
        try:
            fn(*args)
        except (ValueError, KeyError) as e:
            return JSONResponse({"ok": False, "error": _msg(e)}, status_code=400)
        return {"ok": True}

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/icon.png")
    @app.get("/favicon.ico")
    def icon():
        return FileResponse(STATIC / "icon.png", media_type="image/png")

    @app.get("/api/state")
    def state():
        return ctrl.snapshot()

    @app.post("/api/mode")
    def mode(body: dict = Body(...)):
        return run(ctrl.set_mode, body.get("mode"))

    @app.post("/api/raw")
    def raw(body: dict = Body(...)):
        return run(ctrl.set_raw, bool(body.get("on")))

    @app.post("/api/voice")
    def voice(body: dict = Body(...)):
        return run(ctrl.select_voice, body.get("key"))

    @app.post("/api/settings")
    def settings(body: dict = Body(...)):
        return run(ctrl.update_settings, body)

    @app.post("/api/hotkey")
    def hotkey(body: dict = Body(...)):
        return run(ctrl.set_hotkey, body.get("target", ""), body.get("key", ""))

    @app.post("/api/hotkey/pause")
    def hotkey_pause(body: dict = Body(...)):
        return run(ctrl.pause_hotkeys, bool(body.get("on")))

    @app.post("/api/ptt")
    def ptt(body: dict = Body(...)):
        return run(ctrl.ptt, bool(body.get("down")))

    @app.post("/api/cancel")
    def cancel():
        return run(ctrl.cancel)

    @app.post("/api/say")
    def say(body: dict = Body(...)):
        return run(ctrl.say, body.get("text", ""))

    @app.post("/api/reconnect")
    def reconnect():
        return run(ctrl.reconnect)

    @app.post("/api/cable-setup")
    def cable_setup():
        """打開附的 VB-CABLE 資料夾並選好安裝檔。不替使用者執行：授權不允許整合進別的軟體的安裝流程。"""
        exe = cable_setup_path()
        if exe is None:
            return JSONResponse({"ok": False, "error": "包裡沒有附 VB-CABLE，到 https://vb-audio.com/Cable/ 下載"},
                                status_code=404)
        if sys.platform != "win32":
            return JSONResponse({"ok": False, "error": f"請自己打開 {exe.parent}"}, status_code=400)
        subprocess.Popen(["explorer", f"/select,{exe}"])  # noqa: S603,S607 — 只開本機固定的資料夾
        return {"ok": True}

    @app.post("/api/cable-test")
    def cable_test():
        return run(ctrl.test_cable)

    # ---------- 更新 ----------
    @app.post("/api/update/check")
    def update_check():
        if ctrl.updater is None:
            return JSONResponse({"ok": False, "error": "現在沒辦法更新"}, status_code=400)
        return run(ctrl.updater.check_async)

    @app.post("/api/update/install")
    def update_install():
        if ctrl.updater is None:
            return JSONResponse({"ok": False, "error": "現在沒辦法更新"}, status_code=400)
        return run(ctrl.updater.install_async)

    # ---------- 第一次使用的設定引導 ----------
    @app.post("/api/setup")
    def setup(body: dict = Body(...)):
        return run(ctrl.set_setup_done, bool(body.get("done")))

    @app.post("/api/preview")
    def preview(body: dict = Body(...)):
        return run(ctrl.preview, body.get("text", ""), body.get("device") or "default")

    @app.post("/api/shortcut")
    def shortcut():
        from . import winutil
        try:
            return {"ok": True, "path": winutil.create_desktop_shortcut(ROOT)}
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    @app.post("/api/open-mic-privacy")
    def open_mic_privacy():
        from . import winutil
        return run(winutil.open_mic_privacy)

    @app.get("/api/devices")
    def devices():
        from .audio_io import list_devices
        try:
            return list_devices()
        except Exception as e:  # noqa: BLE001 — 沒有音訊系統（測試環境）時回空清單
            return {"inputs": [], "outputs": [], "error": str(e)}

    # ---------- 轉換音檔 ----------
    @app.post("/api/convert")
    async def convert(request: Request, name: str = "", start: str = "", end: str = "", uvr: bool = False,
                      raw: bool = False, voice: str = "", pitch: int | None = None):
        """上傳要轉換的音檔（請求本體就是檔案內容）。只留最近一次的檔案，放在 data/convert。
        start / end 只取一段（秒或 1:23），uvr 先去掉背景音樂，raw 不變聲，
        voice 用哪個聲音（沒給＝目前的），pitch 音高（沒給＝那個聲音的設定）。"""
        if ctrl.convert_state.get("state") == "running":
            return JSONResponse({"ok": False, "error": "上一個音檔還在轉換，等它做完再試"}, status_code=409)
        work = data_dir / "convert"
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        ext = Path(name).suffix.lower()
        src = work / ("input" + (ext if ext.isascii() and len(ext) <= 6 else ""))   # 路徑保持純英文
        size = 0
        with open(src, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_CONVERT_BYTES:
                    f.close()
                    shutil.rmtree(work, ignore_errors=True)
                    return JSONResponse({"ok": False, "error": "檔案太大（上限 500 MB），先剪短或轉成 mp3 再試"},
                                        status_code=413)
                f.write(chunk)
        if size == 0:
            return JSONResponse({"ok": False, "error": "檔案是空的"}, status_code=400)
        return run(ctrl.convert_file, src, Path(name).name or src.name, start, end, uvr, raw, voice or None, pitch)

    @app.post("/api/convert/upload")
    async def convert_upload(request: Request, name: str = ""):
        """新增音效第一步（音檔）：上傳（請求本體就是檔案內容），狀態變 ready，跟網址下載好的一樣等裁剪。"""
        if ctrl.convert_state.get("state") == "running" or ctrl._draft_busy():
            return JSONResponse({"ok": False, "error": "上一個音檔還在轉換，等它做完再試"}, status_code=409)
        ctrl.discard_source()
        work = data_dir / "convert"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        ext = Path(name).suffix.lower()
        src = work / ("input" + (ext if ext.isascii() and len(ext) <= 6 else ""))
        size = 0
        with open(src, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_CONVERT_BYTES:
                    f.close()
                    shutil.rmtree(work, ignore_errors=True)
                    return JSONResponse({"ok": False, "error": "檔案太大（上限 500 MB），先剪短或轉成 mp3 再試"},
                                        status_code=413)
                f.write(chunk)
        if size == 0:
            src.unlink(missing_ok=True)
            return JSONResponse({"ok": False, "error": "檔案是空的"}, status_code=400)
        return run(ctrl.set_source, src, Path(name).name or src.name)

    # ---------- 新增音效的草稿：轉好幾個聲音版本、試聽，再加入 ----------
    @app.post("/api/draft")
    def draft_convert(body: dict = Body(...)):
        """{start, end, uvr, items: [{voice, pitch}]}：voice "" ＝原聲。已經轉好的照樣留著。"""
        items = body.get("items")
        if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
            return JSONResponse({"ok": False, "error": "至少選一個聲音"}, status_code=400)
        return run(ctrl.draft_convert, body.get("start"), body.get("end"), bool(body.get("uvr")), items)

    @app.get("/api/draft/{n}/file")
    def draft_file(n: int):
        try:
            path = ctrl.draft_file(n)
        except KeyError as e:
            return JSONResponse({"ok": False, "error": _msg(e)}, status_code=404)
        return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    @app.post("/api/draft/commit")
    def draft_commit(body: dict = Body(default={})):
        """{keep: [n…], name}：把勾選的版本存進音效板。"""
        keep = body.get("keep")
        if keep is not None and not (isinstance(keep, list) and all(isinstance(k, int) for k in keep)):
            return JSONResponse({"ok": False, "error": "要加入的版本不對"}, status_code=400)
        try:
            return {"ok": True, **ctrl.draft_commit(keep, body.get("name") or None)}
        except ValueError as e:
            return JSONResponse({"ok": False, "error": _msg(e)}, status_code=400)

    @app.post("/api/convert-url")
    def convert_url(body: dict = Body(...)):
        """從網址新增音效，第一步：{url} 只下載聲音到 data/convert，好了狀態變 ready 等裁剪。"""
        if ctrl.convert_state.get("state") == "running":
            return JSONResponse({"ok": False, "error": "上一個音檔還在轉換，等它做完再試"}, status_code=409)
        ctrl.discard_source()
        work = data_dir / "convert"
        shutil.rmtree(work, ignore_errors=True)
        return run(ctrl.convert_url, str(body.get("url") or ""), work)

    @app.get("/api/convert/source")
    def convert_source_file():
        """下載好、等裁剪的聲音（介面上畫波形、試聽用；支援 Range，可以跳著播）。"""
        p = ctrl.source_path()
        if p is None:
            return JSONResponse({"ok": False, "error": "沒有下載好的檔案"}, status_code=404)
        media = {".webm": "audio/webm", ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".opus": "audio/ogg",
                 ".ogg": "audio/ogg", ".mp3": "audio/mpeg", ".wav": "audio/wav"}.get(p.suffix.lower())
        return FileResponse(p, media_type=media or "application/octet-stream", headers={"Cache-Control": "no-store"})

    @app.post("/api/convert/source")
    def convert_source(body: dict = Body(...)):
        """從網址新增音效，第二步：{start, end, uvr, raw, voice, pitch} 用選好的那段轉換（raw = 不變聲，
        voice 沒給＝目前的聲音，pitch 沒給＝那個聲音的設定）。"""
        try:
            pitch = None if body.get("pitch") is None else int(body["pitch"])
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "音高要是 −24 到 +24 的整數"}, status_code=400)
        return run(ctrl.convert_source, body.get("start"), body.get("end"), bool(body.get("uvr")),
                   bool(body.get("raw")), str(body.get("voice") or "") or None, pitch)

    @app.post("/api/convert/discard")
    def convert_discard():
        return run(ctrl.discard_source)

    # ---------- 音效板 ----------
    def sound_call(fn, *args):
        if ctrl.sounds is None:
            return JSONResponse({"ok": False, "error": "音效板沒有啟用"}, status_code=400)
        try:
            return {"ok": True, **(fn(*args) or {})}
        except KeyError as e:
            return JSONResponse({"ok": False, "error": _msg(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": _msg(e)}, status_code=400)

    @app.post("/api/sounds/{sid}/play")
    def sound_play(sid: str):
        return sound_call(ctrl.play_sound, sid)

    @app.post("/api/sounds/{sid}/seek")
    def sound_seek(sid: str, body: dict = Body(...)):
        """時間軸：{pos} 從第幾秒開始播。"""
        try:
            pos = float(body.get("pos"))
        except (TypeError, ValueError):
            pos = -1.0
        if not 0 <= pos < 1e6:      # NaN 也會在這裡擋下
            return JSONResponse({"ok": False, "error": "播放位置不對"}, status_code=400)
        return sound_call(ctrl.seek_sound, sid, pos)

    @app.post("/api/sounds/stop")
    def sound_stop():
        return sound_call(ctrl.stop_sound)

    @app.post("/api/sounds/{sid}/rename")
    def sound_rename(sid: str, body: dict = Body(...)):
        return sound_call(ctrl.rename_sound, sid, str(body.get("name", "")))

    @app.post("/api/sounds/{sid}/pitch")
    def sound_pitch(sid: str, body: dict = Body(...)):
        try:
            pitch = int(body.get("pitch"))
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "音高要是 −24 到 +24 的整數"}, status_code=400)
        voice = body.get("voice")
        return sound_call(ctrl.repitch_sound, sid, pitch, str(voice) if voice else None)

    @app.post("/api/sounds/{sid}/draft")
    def sound_draft(sid: str, body: dict = Body(default={})):
        """{vid}：重新轉換這個版本；沒給：用同一段再加聲音版本。"""
        vid = body.get("vid")
        return sound_call(ctrl.draft_from_sound, sid, None if vid is None else str(vid))

    @app.post("/api/sounds/{sid}/version")
    def sound_version(sid: str, body: dict = Body(...)):
        return sound_call(ctrl.select_sound_version, sid, str(body.get("vid") or ""))

    @app.post("/api/sounds/{sid}/version/delete")
    def sound_version_delete(sid: str, body: dict = Body(...)):
        return sound_call(lambda: {"voice": ctrl.delete_sound_version(sid, str(body.get("vid") or "")).get("voice")})

    @app.post("/api/sounds/{sid}/version/restore")
    def sound_version_restore(sid: str, body: dict = Body(...)):
        return sound_call(lambda: {"voice": ctrl.restore_sound_version(sid, str(body.get("vid") or "")).get("voice")})

    @app.post("/api/sounds/{sid}/delete")
    def sound_delete(sid: str):
        return sound_call(lambda: {"name": ctrl.delete_sound(sid)["name"]})

    @app.post("/api/sounds/{sid}/restore")
    def sound_restore(sid: str):
        return sound_call(lambda: {"name": ctrl.restore_sound(sid)["name"]})

    @app.get("/api/sounds/{sid}/file")
    def sound_file(sid: str, download: bool = False, vid: str | None = None):
        """現在選的版本（或 vid 指定的版本）的音檔。"""
        if ctrl.sounds is None:
            return JSONResponse({"ok": False, "error": "音效板沒有啟用"}, status_code=400)
        try:
            d, v, path = ctrl.sounds.get(sid), ctrl.sounds.version(sid, vid), ctrl.sounds.path(sid, vid)
        except KeyError as e:
            return JSONResponse({"ok": False, "error": _msg(e)}, status_code=404)
        name = f"{d['name']}-{v['voice']}.wav" if v.get("voice") else f"{d['name']}.wav"
        return FileResponse(path, media_type="audio/wav", filename=name if download else None)

    # ---------- 存成音檔（data/takes） ----------
    def take_call(fn, *args):
        if ctrl.takes is None:
            return JSONResponse({"ok": False, "error": "存成音檔沒有啟用"}, status_code=400)
        return sound_call(fn, *args)

    @app.get("/api/takes/{tid}/file")
    def take_file(tid: str, download: bool = False):
        if ctrl.takes is None:
            return JSONResponse({"ok": False, "error": "存成音檔沒有啟用"}, status_code=400)
        try:
            d, path = ctrl.takes.get(tid), ctrl.takes.path(tid)
        except KeyError as e:
            return JSONResponse({"ok": False, "error": _msg(e)}, status_code=404)
        name = f"{d['voice']}-{d['name']}" if d.get("voice") else d["name"]
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .") or "音檔"   # 檔名不能用的字元
        return FileResponse(path, media_type="audio/wav", filename=f"{name}.wav" if download else None)

    @app.post("/api/takes/{tid}/to-sound")
    def take_to_sound(tid: str):
        return take_call(lambda: {"name": ctrl.take_to_sound(tid)["name"]})

    @app.post("/api/takes/{tid}/delete")
    def take_delete(tid: str):
        return take_call(lambda: {"name": ctrl.delete_take(tid)["name"]})

    @app.post("/api/takes/{tid}/restore")
    def take_restore(tid: str):
        return take_call(lambda: {"name": ctrl.restore_take(tid)["name"]})

    # ---------- 聲音包 ----------
    @app.post("/api/voices/import")
    async def voice_import(request: Request, name: str = "", replace: bool = False):
        """上傳 .zip（請求本體就是檔案內容，不需要 multipart）。"""
        tmp_dir = data_dir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=".zip", dir=tmp_dir)
        try:
            with os.fdopen(fd, "wb") as f:
                async for chunk in request.stream():
                    f.write(chunk)
            hint = Path(name).stem if name else None
            key = await asyncio.to_thread(ctrl.import_voice, Path(tmp), replace=replace, name_hint=hint)
        except FileExistsError as e:
            key = e.args[0]
            return JSONResponse({"ok": False, "exists": key,
                                 "error": f"已經有一個叫 {key} 的聲音"}, status_code=409)
        except (ValueError, KeyError) as e:
            return JSONResponse({"ok": False, "error": _msg(e)}, status_code=400)
        finally:
            Path(tmp).unlink(missing_ok=True)
        return {"ok": True, "key": key}

    @app.get("/api/voices/{key}/export")
    def voice_export(key: str):
        try:
            path = ctrl.export_voice(key, data_dir / "exports")
        except KeyError:
            return JSONResponse({"ok": False, "error": f"沒有這個聲音：{key}"}, status_code=404)
        # 傳完就刪，一個聲音就幾百 MB，不要堆在 data\exports
        return FileResponse(path, media_type="application/zip", filename=path.name,
                            background=BackgroundTask(path.unlink, missing_ok=True))

    @app.post("/api/voices/{key}/delete")
    def voice_delete(key: str):
        try:
            return {"ok": True, "trash": ctrl.trash_voice(key)}
        except KeyError:
            return JSONResponse({"ok": False, "error": f"沒有這個聲音：{key}"}, status_code=404)

    @app.post("/api/voices/{key}/rename")
    def voice_rename(key: str, body: dict = Body(...)):
        try:
            return {"ok": True, "key": ctrl.rename_voice(key, str(body.get("name", "")))}
        except FileExistsError as e:
            return JSONResponse({"ok": False, "error": f"已經有一個叫 {e.args[0]} 的聲音，換一個名字"},
                                status_code=409)
        except PermissionError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=409)
        except KeyError as e:
            return JSONResponse({"ok": False, "error": _msg(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    @app.post("/api/voices/restore")
    def voice_restore(body: dict = Body(...)):
        try:
            return {"ok": True, "key": ctrl.restore_voice(str(body.get("trash", "")))}
        except FileExistsError as e:
            return JSONResponse({"ok": False, "error": f"已經有一個叫 {e.args[0]} 的聲音，無法復原"},
                                status_code=409)
        except KeyError:
            return JSONResponse({"ok": False, "error": "找不到要復原的聲音，可能已經清掉了"}, status_code=404)

    @app.post("/api/voices/open-folder")
    def voice_open_folder():
        folder = Path(ctrl.voices.root).resolve()
        if sys.platform != "win32":
            return JSONResponse({"ok": False, "error": f"請自己打開 {folder}"}, status_code=400)
        os.startfile(folder)  # noqa: S606 — 只開本機的 voices 資料夾
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        if not (_host_ok(sock.headers.get("host"), allowed)
                and _origin_ok(sock.headers.get("origin"), sock.headers.get("host"))):
            await sock.close(code=1008)
            return
        await sock.accept()
        if hub.loop is None:
            hub.loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        hub.clients.add(q)
        try:
            await sock.send_json(ctrl.snapshot())
            while True:
                await sock.send_json(await q.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            hub.clients.discard(q)

    return app
