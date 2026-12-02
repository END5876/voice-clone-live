"""網頁介面：FastAPI 提供 REST 操作與 WebSocket 即時推播。只聽 127.0.0.1。"""
from __future__ import annotations

import asyncio
import os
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


def _origin_ok(origin: str | None, host: str | None) -> bool:
    """只接受從本機介面自己發出的請求。瀏覽器跨站請求一定帶 Origin；沒帶的是本機工具或測試，放行。"""
    if not origin:
        return True
    netloc = urlparse(origin).netloc
    return netloc == host or netloc.split(":")[0] in ("127.0.0.1", "localhost") and \
        netloc.split(":")[-1] == (host or "").split(":")[-1]


def create_app(ctrl, hub: EventHub, data_dir: str | Path = "data") -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app):
        hub.loop = asyncio.get_running_loop()
        yield

    app = FastAPI(title="voice-clone-live", lifespan=lifespan)
    data_dir = Path(data_dir)

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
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

    @app.get("/api/state")
    def state():
        return ctrl.snapshot()

    @app.post("/api/mode")
    def mode(body: dict = Body(...)):
        return run(ctrl.set_mode, body.get("mode"))

    @app.post("/api/voice")
    def voice(body: dict = Body(...)):
        return run(ctrl.select_voice, body.get("key"))

    @app.post("/api/settings")
    def settings(body: dict = Body(...)):
        return run(ctrl.update_settings, body)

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
        if not _origin_ok(sock.headers.get("origin"), sock.headers.get("host")):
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
