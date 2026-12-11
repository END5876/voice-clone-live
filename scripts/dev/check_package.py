"""實測解壓好的本體包：真的 GPU、真的引擎，把即時變聲、音效板、存成音檔等功能逐一跑過。

    .venv\\Scripts\\python -X utf8 scripts\\dev\\check_package.py D:\\某處\\voice-clone-live manbo,Taffy

第二個參數是這台 voices\\ 裡的聲音（至少兩個），會先做成聲音包再匯入。連接埠用 8799／9895，不會動到開著的變聲裊器；
PATH 縮到只剩 Windows，模擬別人的電腦。測試音會播到 VB-Cable（Discord 選了 CABLE Output 的話會聽到幾秒）。
會把包裡的 config.yaml 連接埠改掉、留下測試資料，所以**測完的資料夾不能拿去分享**。
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np

DEV = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(DEV), str(DEV / "scripts" / "dev"), str(DEV / "rvc_bridge")]
import pack_ui  # noqa: E402
from protocol import AUDIO, decode_audio, decode_json, recv_frame, send_audio, send_json  # noqa: E402

PKG, KEYS = Path(sys.argv[1]).resolve(), sys.argv[2].split(",")
assert PKG != DEV and not (PKG / ".git").exists(), "不能拿開發資料夾來測"
URL, PORT, RPORT = "http://127.0.0.1:8799", 8799, 9895
WORK = PKG.parent / "check-tmp"
WORK.mkdir(exist_ok=True)
REF = DEV / "voices" / KEYS[0] / "ref.wav"            # 一段真的講話
WIN = os.environ["SystemRoot"]
ENV = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "CUDA", "VIRTUAL"))}
ENV["PATH"] = f"{WIN}\\System32;{WIN};{WIN}\\System32\\Wbem;{WIN}\\System32\\WindowsPowerShell\\v1.0"
results = []


def check(label, ok, info=""):
    results.append((label, bool(ok)))
    print(("OK  " if ok else "FAIL") + f"  {label}" + (f"  {info}" if info != "" else ""), flush=True)
    return bool(ok)


# ================= 1. 變聲引擎：餵真的講話聲 =================
def engine():
    import socket
    import wave
    log = open(WORK / "engine.log", "w", encoding="utf-8")
    p = subprocess.Popen([str(PKG / "engines/rvc/runtime/python.exe"), "-I", "-X", "utf8",
                          str(PKG / "rvc_bridge/rvc_server.py"), "--rvc-dir", str(PKG / "engines/rvc"),
                          "--port", str(RPORT)], cwd=PKG, env=ENV, stdout=log, stderr=log)
    try:
        t0, s = time.time(), None
        while time.time() - t0 < 180 and p.poll() is None:
            try:
                s = socket.create_connection(("127.0.0.1", RPORT), 1)
                break
            except OSError:
                time.sleep(0.5)
        if not check("變聲引擎啟動", s, f"{time.time() - t0:.0f} 秒"):
            return
        s.settimeout(120)

        def req(cmd, params):
            send_json(s, {"id": 1, "cmd": cmd, "params": params})
            while True:
                k, d = recv_frame(s)
                if k != AUDIO:
                    m = decode_json(d)
                    if m.get("id") == 1:
                        if not m["ok"]:
                            raise RuntimeError(m["error"])
                        return m["result"]
        with wave.open(str(REF)) as w:
            sr, a = w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), "<i2").reshape(-1, w.getnchannels())
        a = a.mean(1).astype(np.float32) / 32768
        x = np.interp(np.arange(0, len(a), sr / 16000), np.arange(len(a)), a).astype(np.float32)
        for key in KEYS:
            d = DEV / "voices" / key / "rvc"
            idx = next((str(f) for f in d.glob("added*.index")), "")
            info = req("load", {"pth": str(next(d.glob("*.pth"))), "index": idx, "index_rate": 0.5, "pitch": 4})
            for m in info["f0methods"]:
                req("set", {"f0method": m})
                B, out, ms = info["block_16k"], [], []
                for i in range(0, len(x) - B, B):
                    t = time.perf_counter()
                    send_audio(s, x[i:i + B])
                    while True:
                        k, b = recv_frame(s)
                        if k == AUDIO:
                            break
                    ms.append(1000 * (time.perf_counter() - t))
                    out.append(decode_audio(b))
                y = np.concatenate(out)
                rms, med = float(np.sqrt((y ** 2).mean())), float(np.median(ms))
                check(f"即時變聲 {key}（{m}）", rms > 0.01 and np.isfinite(y).all() and med < 1000 * info["block_time"],
                      f"每塊 {med:.0f} ms，音量 {rms:.3f}")
        info = req("set", {"formant": 2.0, "index_rate": 0.0, "threshold": -45, "rms_mix_rate": 0.5, "block_time": 0.15})
        send_audio(s, x[16000:16000 + info["block_16k"]])
        while recv_frame(s)[0] != AUDIO:
            pass
        check("調整共振峰、索引、靜音門檻、音量跟隨、區塊長度", True)
        s.close()
    except Exception as e:  # noqa: BLE001
        check("變聲引擎", False, repr(e))
    finally:
        p.kill()
        p.wait()
        log.close()
    t = (WORK / "engine.log").read_text(encoding="utf-8", errors="replace")
    check("引擎紀錄沒有錯誤", "Traceback" not in t and "ModuleNotFound" not in t and "Invalid index" not in t)


# ================= 2. 整個程式 =================
def get(path, raw=False):
    with urllib.request.urlopen(URL + path, timeout=30) as r:
        b = r.read()
    return b if raw else json.loads(b)


def post(path, body=None, data=None):
    rq = urllib.request.Request(URL + path, data=data if data is not None else json.dumps(body or {}).encode(),
                                method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(rq, timeout=120) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read())


def st():
    return get("/api/state")


def wait(fn, t=60):
    end = time.time() + t
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except OSError:
            pass
        time.sleep(0.2)
    return None


def errors(s):
    return [x["text"] for x in s["logs"] if x.get("kind") == "error"]


def add_sound(label, start_fn, timeout=120):
    before = len(st()["sounds"])
    r = start_fn()
    if not r.get("ok"):
        return check(label, False, r)
    s = wait(lambda: (x := st()) and x["convert"].get("state") in ("done", "fail") and x, timeout)
    ok = s and s["convert"]["state"] == "done" and len(s["sounds"]) == before + 1
    it = s["sounds"][-1] if ok else None
    return check(label, ok, f"{it['seconds']} 秒" if ok else (s or st())["convert"]) and it


def app():
    from app.config import Config
    c = (PKG / "config.yaml").read_text(encoding="utf-8")
    (PKG / "config.yaml").write_text(c.replace("web_port: 8765", f"web_port: {PORT}").replace("port: 9890", f"port: {RPORT}"),
                                     encoding="utf-8")
    cfg = Config.load(PKG / "config.yaml")
    assert cfg.app.web_port == PORT and cfg.rvc.port == RPORT
    log = open(WORK / "app.log", "w", encoding="utf-8")
    t0 = time.time()
    p = subprocess.Popen([str(PKG / "runtime/python.exe"), "-X", "utf8", "main.py", "--no-browser"], cwd=PKG, env=ENV,
                         stdout=log, stderr=log)
    try:
        if not check("程式打開（還沒有任何聲音）", wait(st, 60), f"{time.time() - t0:.1f} 秒"):
            return
        s = st()
        check("只有即時變聲、第一次的設定引導、名單是空的",
              s["clone_available"] is False and not s["setup_done"] and not s["voices"])
        check("附的工具都在（網址下載、去背景聲）", s["tools"]["url"] and s["tools"]["uvr"], s["tools"])
        check("網頁、圖示", b"<html" in get("/", True)[:300] and len(get("/icon.png", True)) > 1000)
        check("裝置清單", get("/api/devices")["outputs"])
        for k in KEYS:
            z = WORK / f"{k}.zip"
            list(pack_ui.export_voice(k, z))
            r = post(f"/api/voices/import?name={urllib.parse.quote(k)}.zip&replace=false", data=z.read_bytes())
            check(f"匯入聲音包 {k}", r.get("ok"), f"{z.stat().st_size / 1e6:.0f} MB" if r.get("ok") else r)
        post("/api/setup", {"done": True})
        post("/api/voice", {"key": KEYS[0]})
        ok = wait(lambda: (x := st())["voice"] == KEYS[0] and x["backends"]["rvc"] == "ready" and x["rvc_info"], 120)
        check("選聲音，引擎自動啟動並載入", ok, st()["backends"])
        n = wait(lambda: st()["rvc_stats"].get("infer_ms"), 30)
        check("麥克風 → 即時變聲 → 輸出持續在跑", n, f"每塊 {n} ms")
        check("輸出是 VB-Cable", st()["cable"]["output_is_cable"])
        post("/api/cable-test")
        wait(lambda: st()["cable"]["test"]["state"] in ("ok", "fail"), 15)
        check("VB-Cable 另一端收得到聲音", st()["cable"]["test"]["state"] == "ok", st()["cable"]["test"])
        post("/api/settings", {"pitch": 5, "formant": 1, "index_rate": 0.3, "main_volume": 0.8, "f0method": "fcpe"})
        x = st()["settings"]
        check("調整音高、共振峰、音量、音高偵測", (x["pitch"], x["main_volume"], x["f0method"]) == (5, 0.8, "fcpe"))
        post("/api/settings", {"f0method": "rmvpe", "monitor_volume": 0.0})
        post("/api/settings", {"monitor": True})
        time.sleep(1)
        check("側音打開", st()["settings"]["monitor"] is True)
        post("/api/settings", {"monitor": False})
        post("/api/raw", {"on": True})
        time.sleep(1)
        check("原始聲音", st()["raw"] is True, errors(st()))
        t = time.time()
        post("/api/voice", {"key": KEYS[1]})
        ok = wait(lambda: (x := st())["voice"] == KEYS[1] and not x["raw"] and x["backends"]["rvc"] == "ready" and
                  x["status"] != "loading", 60)
        check("換聲音", ok, f"{time.time() - t:.1f} 秒")
        check("改快捷鍵", post("/api/hotkey", {"target": f"voice:{KEYS[1]}", "key": "ctrl+alt+f9"}).get("ok"))

        # ---------- 音效板 ----------
        ff = str(PKG / "engines/ffmpeg/ffmpeg.exe")
        mk = {"mp3": [], "m4a": [], "flac": [], "ogg": ["-c:a", "libvorbis"], "webm": ["-c:a", "libopus"],
              "mp4": ["-f", "lavfi", "-i", "color=s=64x64:d=6", "-shortest", "-c:v", "mpeg4"]}
        files = {}
        for ext, extra in mk.items():
            f = WORK / f"測試.{ext}"
            subprocess.run([ff, "-y", "-loglevel", "error", "-i", str(REF), *extra, str(f)], check=True, env=ENV)
            files[ext] = f

        def up(ext, **q):
            qs = urllib.parse.urlencode({"name": f"測試.{ext}", **q})
            return lambda: post("/api/convert?" + qs, data=files[ext].read_bytes())
        items = {}
        for ext in mk:
            items[ext] = add_sound(f"音效板：{ext} 變聲", up(ext))
        add_sound("音效板：不變聲", up("mp3", raw="true"))
        add_sound("音效板：只取一段＋去掉背景音樂", up("mp4", start="0.5", end="3", uvr="true"))
        add_sound("音效板：不變聲＋只取一段", up("webm", start="1", end="2.5", raw="true"))
        sid = items["mp3"]["id"]
        post(f"/api/sounds/{sid}/play")
        check("按音效播放", wait(lambda: st()["fx_playing"] == sid, 3))
        time.sleep(0.7)
        post("/api/sounds/stop")
        check("停止音效", wait(lambda: not st()["fx_playing"], 3))
        check("音效下載", get(f"/api/sounds/{sid}/file?download=true", True)[:4] == b"RIFF")
        r = post(f"/api/sounds/{sid}/pitch", {"pitch": -3, "voice": KEYS[0]})
        ok = r.get("ok") and wait(lambda: (x := st()) and next(i for i in x["sounds"] if i["id"] == sid)["pitch"] == -3 and
                                  x["convert"].get("state") != "running", 60)
        it = next(i for i in st()["sounds"] if i["id"] == sid)
        check("音效換聲音／音高", ok and it["voice_key"] == KEYS[0], r if not ok else "")
        check("換完回到原本選的聲音", wait(lambda: st()["backends"]["rvc"] == "ready" and st()["voice"] == KEYS[1], 20))
        post(f"/api/sounds/{sid}/rename", {"name": "改名"})
        post(f"/api/sounds/{sid}/delete")
        gone = all(i["id"] != sid for i in st()["sounds"])
        post(f"/api/sounds/{sid}/restore")
        check("音效改名、刪除、復原", gone and any(i["id"] == sid and i["name"] == "改名" for i in st()["sounds"]))
        bad = WORK / "壞掉.mp3"
        bad.write_bytes(b"not audio" * 100)
        post("/api/convert?name=bad.mp3", data=bad.read_bytes())
        wait(lambda: st()["convert"].get("state") == "fail", 20)
        check("壞掉的檔案有說明原因", st()["convert"].get("state") == "fail", st()["convert"].get("error") or st()["convert"].get("text"))
        post("/api/convert-url", {"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw"})
        s = wait(lambda: (x := st())["convert"].get("state") in ("ready", "fail") and x, 120)
        if check("音效板：從網址下載", s and s["convert"]["state"] == "ready", "" if s and s["convert"]["state"] == "ready" else s and s["convert"]):
            check("裁剪用的檔案讀得到", len(get("/api/convert/source", True)) > 1000)
            add_sound("音效板：網址剪一段變聲", lambda: post("/api/convert/source", {"start": "1", "end": "5", "uvr": True}))

        # ---------- 存成音檔 ----------
        post("/api/settings", {"output": "file"})
        # 用 VB-Cable 的另一端當麥克風，播一個音效給自己錄（存成音檔時麥克風不會播出去，不會形成迴圈）
        mic = next((d["name"] for d in get("/api/devices")["inputs"] if d["cable"]), None)
        check("換麥克風", mic and post("/api/settings", {"input_device": mic}).get("ok"), mic)
        time.sleep(1)
        post(f"/api/sounds/{sid}/play")
        time.sleep(0.5)
        post("/api/ptt", {"down": True})
        time.sleep(4)
        post("/api/ptt", {"down": False})
        s = wait(lambda: (x := st()) and not x["takes_pending"] and (x["takes"] or any("麥克風" in t for t in errors(x))) and x, 40)
        if s and s["takes"]:
            tid = s["takes"][-1]["id"]
            check("存成音檔：錄音轉換", get(f"/api/takes/{tid}/file?download=true", True)[:4] == b"RIFF")
            check("存成音檔 → 音效板", post(f"/api/takes/{tid}/to-sound").get("ok"))
        else:
            check("存成音檔：錄音轉換", False, errors(st())[-1:])
        post("/api/settings", {"input_device": ""})
        post("/api/settings", {"output": "live"})
        n0 = st()["settings"]["output"]
        check("切回即時播放", n0 == "live" and wait(lambda: st()["backends"]["rvc"] == "ready", 20))
        r = post(f"/api/voices/{urllib.parse.quote(KEYS[1])}/rename", {"name": "測試改名"})
        check("聲音重新命名（中文）", r.get("ok"), r if not r.get("ok") else "")
        post("/api/voice", {"key": KEYS[0]})
        post("/api/voice", {"key": "測試改名"})
        check("中文名字的聲音載入得了", wait(lambda: (x := st())["voice"] == "測試改名" and x["backends"]["rvc"] == "ready"
                                              and x["status"] not in ("loading", "error"), 40), st()["backends"])
        s = st()
        print("      介面上的錯誤紀錄：", errors(s))
        check("更新功能是開的", s["update"]["enabled"] and s["update"]["version"], s["update"]["version"])
        check("主程式沒有當掉", p.poll() is None)
    finally:
        p.kill()
        p.wait()
        log.close()
    t = (WORK / "app.log").read_text(encoding="utf-8", errors="replace")
    check("沒有缺少套件", "ModuleNotFoundError" not in t and "ImportError" not in t and "DLL load failed" not in t)
    r = PKG / "logs" / "rvc.log"
    t = r.read_text(encoding="utf-8", errors="replace") if r.exists() else ""
    check("引擎沒有缺少套件", t and "ModuleNotFoundError" not in t and "DLL load failed" not in t)
    check("引擎跟著主程式一起結束", wait(lambda: pack_ui._port_free(RPORT), 15))


if __name__ == "__main__":
    for f in (engine, app):
        try:
            f()
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check(f.__name__ + " 中途出錯", False, repr(e))
    print(f"\n{sum(ok for _, ok in results)}/{len(results)} 通過", "" if all(ok for _, ok in results) else "← 有問題", sep="")
    sys.exit(0 if all(ok for _, ok in results) else 1)
